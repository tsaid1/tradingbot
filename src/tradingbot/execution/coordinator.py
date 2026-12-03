"""ExecutionCoordinator: turns a gateway-approved action into broker orders and the follower ledger.

It never authorizes. ``execute`` accepts only an action whose ``GateDecision`` from
``validator.gate_action`` is APPROVE, and sizes it with ``validator.fill_quantity``. What it adds
is what only execution can know: a deterministic idempotency key, a write-ahead intent, broker-side
quote sanity and exposure, the halt switch, protective-order confirmation and recovery after a lost
acknowledgement or a restart. See docs/EXECUTION_CORE.md for the intent state machine.

The never-resend rule: an intent whose submission outcome is unknown (RECORDED after a restart, or
UNRESOLVED after a lost acknowledgement) is looked up at the broker by ``order_ref`` in
``open_orders``, ``executions`` and ``completed_orders``. Whatever is found is adopted, including a
terminal REJECTED or CANCELLED state. An entry or add that was submitted is never resent: it stays
UNRESOLVED, is looked up on every cycle and, after the settle period, opens
UNKNOWN_OUTCOME_ENTRY_NOT_RESENT for a human while new exposure in its instrument is blocked (review
F5). An exit is never sent again under its ref either (rule R, the default exit mode; the bounded
mode never resends it, as before): its cancel is asked after the settle period and
``exit_no_trace_lookups`` no-trace lookups, and once the broker's own records prove it ended,
one replacement may go under ``replacement_ref``. An intent recorded but never submitted (the
process died before the request) is sent once its entry checks pass again. The reasoning is
journaled.
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import hashlib
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from tradingbot.event_models import ReplaySource, TradeAction
from tradingbot.execution.broker import (
    ANCHOR_ENVIRONMENTS,
    TERMINAL_STATUSES,
    WORKING_STATUSES,
    AckLost,
    Broker,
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
    TimeInForce,
    account_values,
    broker_environment,
    supports_price_conditions,
)
from tradingbot.execution.operator_catalog import attribute_hint, release_phrase, settle_phrase
from tradingbot.execution.store import (
    DECLARED_COUNTING_STATES,
    LEDGER_REVERSAL,
    UNRESOLVED_STATES,
    ExecutionStore,
    Intent,
    IntentState,
    LedgerPosition,
    OrderRow,
    Role,
)
from tradingbot.models import (
    Action,
    ExecutionPlan,
    GateDecision,
    Instrument,
    MockPolicy,
    Position,
    PositionSide,
    StrictModel,
)
from tradingbot.risk.gates import Exposure, Proposal, dollar_risk
from tradingbot.risk.gates import error_report as risk_error_report
from tradingbot.risk.gates import evaluate as evaluate_risk
from tradingbot.risk.policy import FamilyRiskTerms
from tradingbot.validator import (
    ANCHOR_MAX_QUOTE_AGE_CEILING_SECONDS,
    ANCHOR_RULE_INCOMPLETE,
    ANCHOR_SIGNAL_TOO_OLD,
    STOP_TOO_FAR_FROM_LIMIT,
    anchor_quote_problem,
    fill_quantity,
    finite_positive,
    risk_levels,
    source_is_fresh,
    stop_distance_limit,
    stop_distance_problem,
)

UNPROTECTED_POSITION = "UNPROTECTED_POSITION"
# The broker could not be read after a fill: protection is unknown, never assumed (review M1).
PROTECTION_UNVERIFIED = "PROTECTION_UNVERIFIED"
MODIFY_NOT_CONFIRMED = "MODIFY_NOT_CONFIRMED"
# A mapped amendment kept a working protective level instead of loosening it (validator).
PROTECTIVE_LEVEL_NOT_LOOSENED = "PROTECTIVE_LEVEL_NOT_LOOSENED"
# An entry or add whose first submission outcome was unknown, that the broker shows no trace of,
# and whose source post is no longer fresh enough to act on: it is never resent.
STALE_AFTER_UNKNOWN_OUTCOME = "STALE_AFTER_UNKNOWN_OUTCOME"
# How far before an intent's creation the completed-orders lookup reaches (clock skew allowance).
COMPLETED_LOOKBACK = timedelta(minutes=5)
# A submit that failed with a definite error (not a lost acknowledgement): never resent.
SUBMIT_ERROR = "SUBMIT_ERROR"
# An unknown outcome older than the broker's lookup horizon: only a human can settle it.
UNKNOWN_OUTCOME_BEYOND_LOOKUP_HORIZON = "UNKNOWN_OUTCOME_BEYOND_LOOKUP_HORIZON"
# An entry or add whose submission outcome is unknown and that the broker still shows no trace of
# after the settle period: it is never resent automatically; a human must settle it (review F5).
UNKNOWN_OUTCOME_ENTRY_NOT_RESENT = "UNKNOWN_OUTCOME_ENTRY_NOT_RESENT"
UNRESOLVED_ENTRY_IN_INSTRUMENT = "UNRESOLVED_ENTRY_IN_INSTRUMENT"
# An exit was not sent because the working entries, earlier exits or protective children could not
# be cancelled or resized first, with the result confirmed at the broker (review R1 / R6).
EXIT_NOT_NETTED = "EXIT_NOT_NETTED"
# An exit was not sent because the broker quote was not usable to price its limit (review S2); the
# broker-side protective stop remains the protection.
EXIT_WITHOUT_QUOTE = "EXIT_WITHOUT_QUOTE"
# The entry's own evidence (its row in open or completed orders, its executions) is missing or
# incomplete, so whether and how much it filled is unknown. Never inferred from a child order: at
# IBKR a bracket child is PreSubmitted before the parent fills and may stay so after it. The
# intent stays UNRESOLVED and new exposure in the instrument is blocked until it is settled.
ENTRY_STATE_UNKNOWN = "ENTRY_STATE_UNKNOWN"
# A broker read failed (open orders, executions, completed orders or positions): the ledger may be
# stale, every position's protection is UNKNOWN and nothing that creates or increases exposure is
# sent until a full sync succeeds (review F1).
BROKER_STATE_UNKNOWN = "BROKER_STATE_UNKNOWN"
BROKER_UNREADABLE = "BROKER_UNREADABLE"
# An idea was stopped out (or closed) while part of its entry or add was still working, and the
# cancel of that remainder could not be confirmed at the broker (review F2).
ENTRY_REMAINDER_NOT_CANCELLED = "ENTRY_REMAINDER_NOT_CANCELLED"
# The life of an entry order (lead's decision, 12 Nov 2026): an OPEN or ADD still working when its
# source post is older than the limit that allowed it to be sent is cancelled (confirmed); and a
# follow-up on an idea whose entry is still working and unfilled cancels that entry first.
ENTRY_EXPIRED_UNFILLED = "ENTRY_EXPIRED_UNFILLED"
ENTRY_CANCELLED_BEFORE_FILL = "ENTRY_CANCELLED_BEFORE_FILL"
ENTRY_CANCEL_UNCONFIRMED = "ENTRY_CANCEL_UNCONFIRMED"
# A publisher exit (CLOSE or REDUCE) arrived while the acknowledgement of an entry or add of its
# idea was unknown: nothing is sent, cancelled or resent for it (an unknown acknowledgement is never
# acted on blindly), so the entry may still hold a protected position after the publisher left.
# A flag only: it blocks nothing, and closes once every entry of the idea has a known, terminal
# outcome and the idea holds nothing, or when the operator acknowledges it.
EXIT_WHILE_ENTRY_UNKNOWN = "EXIT_WHILE_ENTRY_UNKNOWN"
# The broker nets one position per contract: an idea on the opposite side of an open idea in the
# same contract is never opened beside it. A publisher reversal is a close followed by an open.
OPPOSITE_IDEA_IN_SAME_CONTRACT = "OPPOSITE_IDEA_IN_SAME_CONTRACT"
# Multi-asset mapping: a REFERENCE_TRIGGER family needs broker-side price conditions; a broker that
# does not report supporting them never receives a conditional order.
CONDITIONS_UNSUPPORTED = "CONDITIONAL_ORDERS_UNSUPPORTED_BY_BROKER"
# The contract the broker resolves now differs from the one the gateway decided on.
CONTRACT_CHANGED = "CONTRACT_CHANGED_SINCE_DECISION"
# An anchored entry (entry_rule = REFERENCE_AS_COLLAR) is sent only to a broker that positively
# declares itself simulated or paper (owner, 12 November 2026: impossible against the funded
# account). Checked before the intent is recorded and again at the last step before submission.
ENTRY_ANCHOR_PAPER_ONLY = "ENTRY_ANCHOR_PAPER_ONLY"
# The bounded life of an exit order (``ExecutionConfig.exit_validity_seconds``; owner's decision,
# 13 Nov 2026). EXIT_UNFILLED_CANCELLED: an intent reason, the exit outlived its validity and its
# cancel was confirmed at the broker with nothing (or only part) filled. EXIT_CANCEL_UNCONFIRMED:
# an exception, that cancel was asked but not confirmed; the exit may still be working or may have
# filled, nothing is placed for the idea and it resolves only on broker evidence.
# EXIT_OUTCOME_UNKNOWN: an exception, an exit of unknown outcome that this mode never resends.
EXIT_UNFILLED_CANCELLED = "EXIT_UNFILLED_CANCELLED"
EXIT_CANCEL_UNCONFIRMED = "EXIT_CANCEL_UNCONFIRMED"
EXIT_OUTCOME_UNKNOWN = "EXIT_OUTCOME_UNKNOWN"
# An exception: the broker reports an exit of the idea filled beyond the fills the ledger has
# applied for it (its executions have not caught up). No stop is placed again meanwhile; it
# resolves once the ledger has applied them (or the idea is flat).
EXIT_FILLS_NOT_APPLIED = "EXIT_FILLS_NOT_APPLIED"
# Default exit mode: an exit ended without flattening the idea and its stop was placed again, but
# the target the exit netting cancelled was not (a target placed apart from the stop, outside their
# one-cancels-other bracket, could sell together with it more than is held). A record for a human;
# it blocks nothing.
PROTECTIVE_TARGET_NOT_REPLACED = "PROTECTIVE_TARGET_NOT_REPLACED"
# Default exit mode: an exit that had ended (so its stop was placed again) is seen working at the
# broker under its own ref (review SHOULD FIX 1, second line). The intent becomes WORKING again, so
# it counts as committed and the stop placed again is cancelled or resized beside it; a record for
# a human, resolved once the idea is flat or the exit has ended again (review R2-4).
EXIT_SEEN_AFTER_ITS_END = "EXIT_SEEN_AFTER_ITS_END"
# Default exit mode, review R2-1 (one stale read must not remove the restored stop for good): an
# exit seen working after its end that the broker then shows ended again (journal
# EXIT_ENDED_AGAIN) may have its stop placed again, once per such end, at most this many times per
# exit; after that the bot no longer follows its flips (EXIT_SEEN_AFTER_ITS_END stays open, saying
# so, until the idea is flat).
STOP_RESTORES_AFTER_REVIVAL = 2
EXIT_ENDED_AGAIN = "EXIT_ENDED_AGAIN"
# Review S1: a revived exit shown ended is cancelled, and the cancel confirmed, before its end
# counts (journal EXIT_REVIVED_CANCEL_REQUESTED, at most this many times per exit). A confirmed
# cancel is reported to the operator (EXIT_CANCELLED_TO_CONFIRM_END, a record and the intent's
# public reason); an unconfirmed one opens EXIT_CANCEL_UNCONFIRMED.
REVIVED_EXIT_CANCEL_ATTEMPTS = 3
EXIT_REVIVED_CANCEL_REQUESTED = "EXIT_REVIVED_CANCEL_REQUESTED"
EXIT_CANCELLED_TO_CONFIRM_END = "EXIT_CANCELLED_TO_CONFIRM_END"
# Default exit mode, review S2 (the resend of an exit of unknown outcome). Before such an exit is
# sent again under its ref, the bot asks the broker to cancel it (journal RESEND_CANCEL_REQUESTED,
# then RESEND_CANCEL_RESULT), so a hidden original is ended before a second order can exist. It is
# sent again only when the broker answers that no such order works and still shows no trace of
# it; an exit that had been seen working after its end is never sent again. Not sent again (the
# cancel not confirmed, a revived exit, or the submission budget spent):
# UNKNOWN_OUTCOME_EXIT_NOT_RESENT, a record the operator settles, blocking new exposure in the
# instrument; at most RESEND_CANCEL_ATTEMPTS cancels per exit (counted from the journal), then
# EXIT_NOT_RESENT is journaled and nothing more is asked or journaled per cycle. The broker showed
# the original after that cancel: it is adopted, never sent again, and if it ends unfilled while
# the idea still holds a position EXIT_FOUND_BEFORE_RESEND tells the operator (blocking nothing).
RESEND_CANCEL_ATTEMPTS = 3
RESEND_CANCEL_REQUESTED = "RESEND_CANCEL_REQUESTED"
RESEND_CANCEL_RESULT = "RESEND_CANCEL_RESULT"
EXIT_NOT_RESENT = "EXIT_NOT_RESENT"
UNKNOWN_OUTCOME_EXIT_NOT_RESENT = "UNKNOWN_OUTCOME_EXIT_NOT_RESENT"
EXIT_FOUND_BEFORE_RESEND = "EXIT_FOUND_BEFORE_RESEND"
# Rule R (the owner's decisions 1 and 2 of DECIDED 61, clarified by DECIDED 62; default exit mode
# only). After a submission whose acknowledgement was lost, no second order is ever sent under the
# same reference: "not found", elapsed time, an unchanged position and any number of no-trace
# lookups prove nothing (the RESEND_CANCEL_RESULT "NOT_FOUND" is held back like "UNCONFIRMED").
# Once the broker's own records prove the original ended (a terminal row for every order sent
# under its ref, none listed working), the position is confirmed over the reconciliation window,
# no order that is not the bot's works on the exit side and the publisher's exit still applies,
# ONE replacement is sent under ``replacement_ref`` (EXIT_REPLACEMENT_RECORDED, written ahead with
# the new intent in one transaction before anything is submitted). The original plus at most one
# replacement: never a third order for one publisher exit. When the end is proven but nothing is
# sent, EXIT_REPLACEMENT_NOT_SENT (a row and a record to acknowledge) says why: SUPERSEDED (a
# later publisher exit of the idea was submitted: that exit decides; the owner's DECIDED 66: one
# refused, halted or never sent does not supersede), IDEA_FLAT, OPERATOR_SATISFIED (the operator
# completed the exit), OPERATOR_TOOK_OVER (any other applied settlement, release or attribution),
# ALREADY_REPLACED (the ended order is itself the replacement), or the code of the check that
# refused the replacement.
EXIT_REPLACEMENT_RECORDED = "EXIT_REPLACEMENT_RECORDED"
EXIT_REPLACEMENT_NOT_SENT = "EXIT_REPLACEMENT_NOT_SENT"
EXIT_REPLACEMENT_WAITING = "EXIT_REPLACEMENT_WAITING"
REPLACEMENT_SUFFIX = ".R1"
SUPERSEDED, IDEA_FLAT, ALREADY_REPLACED = "SUPERSEDED", "IDEA_FLAT", "ALREADY_REPLACED"
OPERATOR_SATISFIED, OPERATOR_TOOK_OVER = "OPERATOR_SATISFIED", "OPERATOR_TOOK_OVER"
# The one alert for shares held without a working stop (DECIDED 62, point 3; default exit mode):
# after every completed reconciliation cycle (``recover``), for every idea holding shares, either
# the bot's own working stop covers the whole held quantity and no record of this class is open,
# or exactly one is. A resting exit commits shares but is no stop cover. HELD_WITHOUT_WORKING_STOP
# is the whole class: only ``_alert_without_stop``, at the end of the cycle, opens, updates or
# resolves it, so one stretch without a stop is one record (and one notification), whatever
# happens inside a cycle. UNPROTECTED_POSITION is not of this class: it is raised and resolved by
# the protection check exactly as before rule R (blocking, its own text, no count of shares
# without a stop). The text names three quantities (held; without a working stop; may still be
# sold or bought by the unresolved or resting exits, this idea's and, in a contract ideas share,
# the other ideas') and follows them (WITHOUT_STOP_TEXT_CHANGED, one row per change, no new
# record).
HELD_WITHOUT_WORKING_STOP = "HELD_WITHOUT_WORKING_STOP"
WITHOUT_STOP_KINDS = (HELD_WITHOUT_WORKING_STOP,)
WITHOUT_STOP_TEXT_CHANGED = "WITHOUT_STOP_TEXT_CHANGED"
UNKNOWN_EXIT_TEXT_CHANGED = "UNKNOWN_EXIT_TEXT_CHANGED"
# Rule R, review round 4 (the REDUCE case): a stop the upkeep cut because the broker held less
# than the ledger less every exit that may still work (``_maintain_protection``) is placed again
# once the evidence allows it (``_return_cut_stops``).
CUT_STOP_REASON = "the broker holds nothing this order may cover"
PROTECTIVE_STOP_RETURN_SUBMIT = "PROTECTIVE_STOP_RETURN_SUBMIT"


def replacement_ref(order_ref: str) -> str:
    """The deterministic reference of the one replacement of an exit (rule R, DECIDED 61)."""
    return f"{order_ref}{REPLACEMENT_SUFFIX}"


# Default exit mode, review S2 / D1: an order under an exit's ref listed working while the idea is
# flat, while the exit has already filled (by another submission under the same ref), beside a
# second order under that same ref, or (an exit sent again after no-trace lookups) beyond what the
# broker holds would carry the exit out a second time. It is cancelled and the cancel confirmed
# (every listed order under the ref; then each of them, by the broker's own order id, unlisted and
# in the completed orders), at most SURPLUS_EXIT_CANCEL_ATTEMPTS times per exit. The
# operator is told once (SURPLUS_EXIT_ORDER, a record to acknowledge); an unconfirmed cancel opens
# EXIT_CANCEL_UNCONFIRMED, resolved on that same evidence. A FILLED exit is never revived. The
# confirmed end is evidence for every attempt only when it ended as many orders as were submitted.
SURPLUS_EXIT_CANCEL_ATTEMPTS = 3
SURPLUS_EXIT_ORDER = "SURPLUS_EXIT_ORDER"
SURPLUS_EXIT_CANCEL_REQUESTED = "SURPLUS_EXIT_CANCEL_REQUESTED"
SURPLUS_EXIT_CANCELLED = "SURPLUS_EXIT_CANCELLED"
SURPLUS_EXIT_NOT_CANCELLED = "SURPLUS_EXIT_NOT_CANCELLED"
# Review round 2, S1: the surplus cancel's own record (default mode only; not the bounded mode's
# or review S1's EXIT_CANCEL_UNCONFIRMED, which other rules resolve on other evidence). EVIDENCE
# class, blocks new exposure in the instrument (the order may still work beside a flat contract),
# resolved only by a confirmed cancel or once each order it named is unlisted and in the
# completed orders.
SURPLUS_EXIT_CANCEL_UNCONFIRMED = "SURPLUS_EXIT_CANCEL_UNCONFIRMED"
# The owner's decision on review c20a (default mode): while an earlier exit's cancel is unconfirmed
# (EXIT_CANCEL_UNCONFIRMED of review S1, or SURPLUS_EXIT_CANCEL_UNCONFIRMED), its last known
# unfilled quantity counts as committed, and a later exit that together with it could exceed the
# position is refused (EXIT_NOT_NETTED, problem UNCONFIRMED_EXIT_WOULD_OVERCOMMIT). When that
# refusal leaves shares without a working stop, this record (EVIDENCE, blocking new exposure in the
# instrument) tells the operator at once: the held quantity, the unresolved order and the action.
EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT = "EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT"
UNCONFIRMED_EXIT_WOULD_OVERCOMMIT = "UNCONFIRMED_EXIT_WOULD_OVERCOMMIT"
# The owner's decision on the stop after a manual settlement (default mode): a settlement alone
# never places a stop. It is placed again only when the broker's own records show the settled exit
# can no longer execute (a terminal row for each submission, none listed working), the position is
# confirmed over the reconciliation window, and every working order on the contract is accounted
# for (only the uncovered quantity). Otherwise this record (EVIDENCE, blocking new exposure in the
# instrument) leaves protection to the operator and says why.
STOP_WITHHELD_AFTER_SETTLEMENT = "STOP_WITHHELD_AFTER_SETTLEMENT"
# Round 3, review B2: the rule holds for EVERY settled exit (a REDUCE whose netting only resized
# the stop as much as a CLOSE whose netting cancelled it). Until this row records that the broker's
# own records proved its end, an exit settled NOT_AT_BROKER or CANCELLED counts as committed for
# its last known unfilled quantity (``_maybe_live_exits``): the stop is never sized up beside it.
SETTLED_EXIT_END_PROVEN = "SETTLED_EXIT_END_PROVEN"
# Journaled when the withheld record's missing condition changes (its text follows it; once per
# change, never per sync).
STOP_WITHHELD_REASON = "STOP_WITHHELD_REASON"
# The open records whose exit may still work although its intent has ended (default mode).
LIVE_RECORD_KINDS = ("EXIT_CANCEL_UNCONFIRMED", "SURPLUS_EXIT_CANCEL_UNCONFIRMED")
# Touch mode: once the netting has cleared the way (the stop's cancel confirmed, the position
# unchanged), the exit is priced again from fresh reads for at most this long, one every
# EXIT_REQUOTE_INTERVAL_SECONDS (at least one read); none usable: nothing is sent (EXIT_WITHOUT_QUOTE,
# AFTER_NETTING).
EXIT_REQUOTE_SECONDS = 3.0
EXIT_REQUOTE_INTERVAL_SECONDS = 0.25


# An operator settled an intent of unknown outcome (execution.settlement): the instrument stays
# blocked until a full broker sync and reconciliation after it show no open safety discrepancy in
# that contract; only that evidence resolves it, never the operator.
OPERATOR_SETTLEMENT_UNVERIFIED = "OPERATOR_SETTLEMENT_UNVERIFIED"
# The broker later showed a fill, a working order or a completed order for an intent an operator
# settled as NOT_AT_BROKER or CANCELLED (review F1): the fill is recorded as it happened, the intent
# takes the broker's state, new exposure in the contract is blocked and reconciliation stays unclean
# until a verified clear. Never a normal adoption.
SETTLED_INTENT_CONTRADICTED = "SETTLED_INTENT_CONTRADICTED"
# Review F10: the broker's own executions for an intent settled FILLED replaced the declaration and
# differ from it (quantity or average price). Blocks new exposure in the contract only when the
# quantity differs (its detail then starts QUANTITY_DIFFERS); CLEAR-class.
SETTLEMENT_DIFFERS_FROM_BROKER = "SETTLEMENT_DIFFERS_FROM_BROKER"
QUANTITY_DIFFERS = "QUANTITY_DIFFERS"
# The gate on an exit's declared remainder once its order is over with fewer executions than
# declared (the lead's decision on the review of e26e2c6, item 2; the owner's DECIDED 78, point
# 2): the broker's position in the contract, confirmed over the reconciliation window, holds the
# shares the ledger would hold with them given back, with every other order of unknown outcome
# counted as not filled (GIVE_BACK; correction 2), holds what the ledger holds with the
# declaration (DECLARATION: kept), or is unconfirmed, agrees with neither, or cannot tell the two
# apart beside orders of unknown outcome, or holds the given-back ledger only if such an order
# filled (AMBIGUOUS; held: still counted, blocked, reconsidered at every sync). Journal:
# DECLARED_FILL_KEPT, DECLARED_FILL_HELD (once per change of its text).
GIVE_BACK, DECLARATION = "GIVE_BACK", "DECLARATION"
UNCONFIRMED, NEITHER, AMBIGUOUS = "UNCONFIRMED", "NEITHER", "AMBIGUOUS"
DECLARED_FILL_KEPT, DECLARED_FILL_HELD = "DECLARED_FILL_KEPT", "DECLARED_FILL_HELD"
# Correction 1, item 4: a FILLED declaration an earlier version recorded (no ``declared_rule``
# mark) and did not finish. That version kept the declared PART as its total and applied the
# broker's executions on top, so this version never processes such a row: it leaves its
# quantities alone, applies none of that order's executions while this blocking record is open,
# and names the row. The operator ends it with the order's total (``settle <ref> FILLED``), which
# re-bases the row under this version's rule only if the broker's position then agrees, or with a
# CLEAR once the contract reconciles clean as it stands (the ledger kept, the row re-based so that
# the held executions replace it). Journal: EARLIER_DECLARATION_REBASED once it is.
DECLARED_FILL_FROM_EARLIER_VERSION = "DECLARED_FILL_FROM_EARLIER_VERSION"
EARLIER_DECLARATION_REBASED = "EARLIER_DECLARATION_REBASED"
# Correction 1 (the review's startup invariant): an order row whose filled quantity differs from
# the sum of the store's fills for it (``_check_order_fills``). Blocking, CLEAR-class.
ORDER_FILLS_DISAGREE = "ORDER_FILLS_DISAGREE"
# The intent reasons an operator settlement that declared no (further) fill leaves behind.
SETTLED_WITHOUT_FILL_REASONS = ("OPERATOR_SETTLED_NOT_AT_BROKER", "OPERATOR_SETTLED_CANCELLED")
# The owner's decision 61, point 3 (default exit mode): the two operator releases
# (execution.settlement). OPERATOR_RELEASE_ATTESTED: the owner attested an exit absent at the
# broker for every client; it stands in for the terminal records only. ATTESTED_EXIT_RELEASED:
# journaled once, by a normal cycle, when that exit stops counting as committed (the position
# confirmed over the window, every exit-side order the bot's own, nothing seen under its ref).
# ATTESTATION_VOID: anything under the ref seen at the broker after the attestation; the
# attestation never counts again. OPERATOR_EXECUTION_ATTRIBUTED: one row per broker execution an
# operator allocated to an idea. Both releases journal a refusal under their own name with status
# REFUSED (the owner's decision 62): every reader takes only status APPLIED.
# SETTLED_EXIT_WHILE_FLAT: the text of a flat idea's OPERATOR_SETTLEMENT_UNVERIFIED changed to
# say that its settled exit may still work (journaled once per change).
OPERATOR_RELEASE_ATTESTED = "OPERATOR_RELEASE_ATTESTED"
ATTESTED_EXIT_RELEASED = "ATTESTED_EXIT_RELEASED"
ATTESTATION_VOID = "ATTESTATION_VOID"
OPERATOR_EXECUTION_ATTRIBUTED = "OPERATOR_EXECUTION_ATTRIBUTED"
SETTLED_EXIT_WHILE_FLAT = "SETTLED_EXIT_WHILE_FLAT"
RELEASE_EVENTS = (OPERATOR_RELEASE_ATTESTED, ATTESTED_EXIT_RELEASED, ATTESTATION_VOID)
# The operator's applied interventions that take an exit over (DECIDED 62, point 2): the
# settlement's rows, the attestation release and the execution attribution. Only a row whose
# ``status`` is APPLIED counts: a refused release or attribution is journaled under the same event
# with status REFUSED, a refused settlement is OPERATOR_ACTION_REFUSED, and an acknowledgement is
# not one of these events. The releases' names are the constants above (one source).
TAKEOVER_EVENTS = ("OPERATOR_SETTLEMENT", "OPERATOR_SETTLEMENT_CORRECTED",
                   OPERATOR_RELEASE_ATTESTED, OPERATOR_EXECUTION_ATTRIBUTED)
# The records ``_maintain_protection`` resolves once an idea is flat (an attribution that
# flattened an idea makes the next cycle visit it; see ``_attributed_upkeep``).
FLAT_RESOLVED_KINDS = (
    "UNPROTECTED_POSITION", "PROTECTION_UNVERIFIED", "PROTECTIVE_TARGET_NOT_REPLACED",
    "EXIT_SEEN_AFTER_ITS_END", "EXIT_CANCELLED_TO_CONFIRM_END", "EXIT_FOUND_BEFORE_RESEND",
    "EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT", "STOP_WITHHELD_AFTER_SETTLEMENT",
)
# The broker session dropped (runtime service): new exposure everywhere is refused until the
# session is back, a full sync has succeeded and a reconciliation shows nothing unexplained.
BROKER_RECONNECT_PENDING = "BROKER_RECONNECT_PENDING"


class BrokerUnreadable(BrokerError):
    """A full broker sync failed: the coordinator cannot tell what the account holds."""

# An open exception of one of these kinds on any idea blocks new exposure in that instrument.
INSTRUMENT_BLOCKING_KINDS = (
    LEDGER_REVERSAL,
    ENTRY_REMAINDER_NOT_CANCELLED,
    UNPROTECTED_POSITION,
    PROTECTION_UNVERIFIED,
    ENTRY_STATE_UNKNOWN,
    OPERATOR_SETTLEMENT_UNVERIFIED,
    SETTLED_INTENT_CONTRADICTED,
    SETTLEMENT_DIFFERS_FROM_BROKER,  # only with QUANTITY_DIFFERS (see _instrument_block)
    DECLARED_FILL_FROM_EARLIER_VERSION,  # an earlier version's unfinished declaration (item 4)
    ORDER_FILLS_DISAGREE,  # the store's per-order invariant broken (correction 1)
    UNKNOWN_OUTCOME_EXIT_NOT_RESENT,  # default exit mode only (review S2)
    SURPLUS_EXIT_CANCEL_UNCONFIRMED,  # default exit mode only (review S2, round 2 S1)
    EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT,  # default exit mode only (owner, review c20a)
    STOP_WITHHELD_AFTER_SETTLEMENT,  # default exit mode only (owner, stop after settlement)
)
# An open exception of one of these kinds (no idea) blocks every OPEN and ADD (BROKER_UNREADABLE).
ACCOUNT_BLOCKING_KINDS = (BROKER_STATE_UNKNOWN, BROKER_RECONNECT_PENDING)


def default_halt_file() -> Path:
    override = os.environ.get("TRADINGBOT_HALT_FILE")
    return Path(override) if override else Path.home() / ".local" / "state" / "tradingbot" / "HALT"


class ExecutionConfig(StrictModel):
    # Emergency halt: while this file exists nothing that could add exposure is submitted or
    # amended; working entries are cancelled and protective orders are still sized (review R7).
    halt_file: Path = Field(default_factory=default_halt_file)
    accepted_quote_qualities: frozenset[QuoteQuality] = frozenset({QuoteQuality.LIVE})
    # When set, the coordinator refuses to trade against any other broker account.
    expected_account: str | None = None
    # A lookup that finds no trace leads to at most this many submissions in total for one intent.
    max_submit_attempts: int = Field(default=2, ge=1, le=5)
    # Reconciliation reports an unresolved intent older than this as stuck.
    stuck_after_seconds: int = Field(default=60, gt=0)
    # After an unknown submit outcome, "no trace at the broker" may be concluded only once this long
    # has passed since the request (open orders can lag a fresh submission at the broker).
    settle_seconds: float = Field(default=10.0, ge=0)
    # An exit of unknown outcome is resent only after at least this many consecutive lookups that
    # all show no trace, spread over at least ``settle_seconds`` (review F5).
    exit_no_trace_lookups: int = Field(default=3, ge=3, le=20)
    # An entry or add older than this (since its intent was recorded) is never resent.
    max_intent_age_seconds: int = Field(default=120, gt=0)
    # An exit older than this is re-priced from a fresh quote before it is sent; with no usable
    # quote it ends REFUSED with an EXIT_WITHOUT_QUOTE exception. Never sent at a stale price.
    max_exit_intent_age_seconds: int = Field(default=120, gt=0)
    # How far back the broker's executions / completed-orders queries reach (IBKR: the current
    # day). An unknown outcome older than this can never be proven absent: it is never resent.
    lookup_horizon_seconds: int = Field(default=6 * 3600, gt=0)
    # Cancel / resize confirmation before an exit: this many broker reads, this far apart.
    confirm_attempts: int = Field(default=3, ge=1, le=20)
    confirm_wait_seconds: float = Field(default=0.0, ge=0, le=5)
    # Time in force of protective stop and target children. GTC by default; DAY for an account or
    # experiment that allows DAY orders only (a DAY stop expires at the session end and the
    # position is then reported without protection until a human acts).
    protective_tif: TimeInForce = TimeInForce.GTC
    # How a REDUCE / CLOSE limit is priced from the fresh broker quote (owner's decision, 13 Nov
    # 2026, for the paper experiment). "COLLAR" (default, unchanged): the touch moved by the policy
    # collar (a SELL at the bid less ``max_price_deviation_pct``, snapped up; a BUY at the ask plus
    # it, snapped down). "TOUCH": exactly at the touch, a SELL at the bid snapped UP to the tick and
    # a BUY at the ask snapped DOWN, so the limit is never through the observed touch.
    exit_price_policy: Literal["COLLAR", "TOUCH"] = "COLLAR"
    # The bounded life of an exit order. None (default, unchanged): an exit works until it fills or
    # its time in force ends. Set: an exit still working this many seconds after it was sent is
    # cancelled by ``sync`` and the cancel confirmed at the broker. Confirmed with nothing or part
    # filled: the intent ends CANCELLED with EXIT_UNFILLED_CANCELLED and the protective stop the
    # exit netting cancelled is placed again for what is still held (once per exit), in the same
    # sync. Not confirmed: EXIT_CANCEL_UNCONFIRMED is opened, the cancel is asked again at the next
    # sync and nothing is placed for the idea. In this mode an exit of unknown outcome is never
    # resent either (EXIT_OUTCOME_UNKNOWN): it resolves on broker evidence only.
    # In both modes an exit that ENDS without flattening the idea (rejected, cancelled, refused or
    # halted; never one reported filled, never while any exit of the idea may be live) gives the
    # idea back the stop its netting cancelled (``_settle_ended_exits``). Only in the default mode a
    # stop is also placed again when the idea had a target (the target is not; see
    # PROTECTIVE_TARGET_NOT_REPLACED); the bounded mode leaves that case to a human, as before.
    exit_validity_seconds: float | None = Field(default=None, gt=0)
    # THE FLOOR (paper-portfolio-1 only, DECIDED 89; additive, False by default = unchanged): in
    # the bounded mode as well, an idea WITH a target gets its stop back after an exit that ended
    # without flattening it, exactly as the default mode does (the stop alone; the target is not
    # placed again and PROTECTIVE_TARGET_NOT_REPLACED records it). Set only by the runtime's
    # ``runtime.paper.PORTFOLIO_EXECUTION_OVERRIDES``.
    restore_stop_beside_target: bool = False
    # PF3 (paper-portfolio-1 only, DECIDED 94; additive, False by default = unchanged): the owner's
    # attribution of a manual exit (settlement.attribute_executions) is admitted in the bounded
    # mode as well. Set only by ``runtime.paper.PORTFOLIO_EXECUTION_OVERRIDES``.
    attribution_in_bounded_mode: bool = False

    @model_validator(mode="after")
    def _touch_needs_a_bounded_life(self):
        # The never-resend rule for exits belongs to the bounded mode: a touch exit without it (no
        # bounded life, resent after no-trace lookups) is refused.
        if self.exit_price_policy == "TOUCH" and self.exit_validity_seconds is None:
            raise ValueError('exit_price_policy="TOUCH" requires exit_validity_seconds')
        return self


class ExecutionOutcome(StrictModel):
    order_ref: str
    source_id: str
    action_id: str
    action: Action
    idea_id: str
    state: IntentState
    filled_quantity: int = 0
    avg_fill_price: str | None = None
    protection: str = "NOT_REQUIRED"  # CONFIRMED | UNPROTECTED | UNKNOWN | PENDING | NOT_REQUIRED
    duplicate: bool = False
    gate_reasons: list[str] = Field(
        default_factory=list
    )  # the gateway's APPROVE reasons, as recorded
    reasons: list[str] = Field(default_factory=list)  # execution reasons (refusal, reject, halt)

    @property
    def replay_status(self) -> str:
        """The outcome in the replay journal's vocabulary (event_models.ActionOutcome.status)."""
        if self.protection in ("UNPROTECTED", "UNKNOWN"):
            return "EXCEPTION"
        if self.state in (IntentState.FILLED, IntentState.APPLIED):
            return "EXECUTED"
        if self.state == IntentState.CANCELLED:
            return "EXECUTED" if self.filled_quantity else "CANCELLED"
        if self.state in UNRESOLVED_STATES:
            return "UNRESOLVED"
        return self.state.value  # WORKING, REJECTED, HALTED, REFUSED


def order_ref_for(source_id: str, revision: int, action_id: str) -> str:
    """Deterministic idempotency key: one post revision and action always map to one ref."""
    digest = hashlib.sha256(f"{source_id}\x1f{revision}\x1f{action_id}".encode()).hexdigest()
    return f"TB-{digest[:20]}"


def stop_ref(entry_ref: str) -> str:
    return f"{entry_ref}.STP"


def target_ref(entry_ref: str) -> str:
    return f"{entry_ref}.TGT"


def backstop_ref(entry_ref: str) -> str:
    return f"{entry_ref}.BKS"


def _anchored_limit(plan: ExecutionPlan | None) -> Decimal | None:
    """The gateway's anchored entry limit, when the entry was approved under REFERENCE_AS_COLLAR."""
    if plan is not None and plan.entry_rule == "REFERENCE_AS_COLLAR":
        return plan.entry_limit
    return None


def _anchor_quote_age(plan: ExecutionPlan | None) -> float | None:
    """The per-side quote freshness of an anchored entry's plan (None otherwise)."""
    return plan.anchor_max_quote_age_seconds if _anchored_limit(plan) is not None else None


def _held_stop(plan: ExecutionPlan | None, stop: Decimal | None) -> Decimal | None:
    """The stop an entry's limit is checked against at the execution core under the family stop
    rule (any entry whose plan carries ``max_stop_distance``): held in the execution series; a
    reference-series stop is the gateway's to check."""
    if plan is None or not plan.max_stop_distance or plan.protection_series != "EXECUTION":
        return None
    return stop


def _stop_spec(plan: ExecutionPlan | None) -> str | None:
    # A reference-series stop (REFERENCE_TRIGGER) is checked by the gateway only.
    if plan is None or plan.protection_series != "EXECUTION":
        return None
    return plan.max_stop_distance


def _plan_of(raw: str | None) -> ExecutionPlan | None:
    return ExecutionPlan.model_validate_json(raw) if raw else None


def _exit_condition(plan: ExecutionPlan, long: bool, level, kind: str) -> PriceCondition:
    """The broker-side condition on the reference series that releases an exit: a long's stop
    below / target above its level, a short's the other way round."""
    below = (kind == "stop") == long
    return PriceCondition(
        contract=ContractRef.model_validate_json(plan.reference_contract),
        direction=ConditionDirection.BELOW if below else ConditionDirection.ABOVE,
        trigger_price=level,
        released_order_type=OrderType.MKT,
    )


def _dec(value: str | None) -> Decimal | None:
    if value is None:
        return None
    try:
        d = Decimal(value)
    except (InvalidOperation, ValueError, TypeError):
        return None
    return d if d.is_finite() and d > 0 else None


def snap_to_tick(price: Decimal, tick: Decimal, rounding: str) -> Decimal:
    """``price`` moved to a multiple of ``tick``: ROUND_FLOOR (down) or ROUND_CEILING (up). Used
    only for collar-bounded limits, always in the direction that keeps the limit inside the
    collar (a buy limit down, a sell limit up). Stop and target prices are never snapped: an
    off-tick one is refused, so a protective stop can never be loosened by rounding."""
    return (price / tick).to_integral_value(rounding) * tick


def _contract_from(raw: str | None) -> ContractRef | None:
    return ContractRef.model_validate_json(raw) if raw else None


def _rule_problems(contract: ContractRef, quantity: int | None, **prices) -> list[str]:
    """The contract's tick and size rules, as typed refusal reasons (never silently rounded)."""
    out = []
    if quantity is not None and not contract.on_increment(quantity):
        out.append("QUANTITY_OFF_INCREMENT")
    for name, price in prices.items():
        if price is not None and not contract.on_tick(price):
            out.append(f"{name.upper()}_PRICE_OFF_TICK")
    return out


def _field(order: BrokerOrder, name: str):
    """A working order's amendable level: a price field, or its condition's trigger level."""
    if name == "trigger_price":
        return order.condition.trigger_price if order.condition else None
    return getattr(order, name)


def _intent_state(status: OrderStatus, filled: int, quantity: int) -> IntentState:
    if status == OrderStatus.FILLED or (filled >= quantity > 0):
        return IntentState.FILLED
    if status in (OrderStatus.REJECTED, OrderStatus.INACTIVE):
        return IntentState.CANCELLED if filled else IntentState.REJECTED
    if status in (OrderStatus.CANCELLED, OrderStatus.API_CANCELLED):
        return IntentState.CANCELLED
    if status == OrderStatus.UNKNOWN:
        return IntentState.UNRESOLVED
    return IntentState.WORKING


class ExecutionStoreLocked(RuntimeError):
    """Another live coordinator holds this execution store (safety review R5)."""


def _lock_store(store_path: Path) -> int:
    """Take an exclusive, non-blocking lock beside the store for the life of the coordinator.
    The OS releases it when the process dies, so a crash never leaves a stale lock."""
    lock_path = store_path.with_name(store_path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        holder = os.pread(fd, 64, 0).decode(errors="replace").strip() or "unknown"
        os.close(fd)
        raise ExecutionStoreLocked(
            f"execution store {store_path} is in use by another coordinator (pid {holder}); "
            "refusing to start a second one on it"
        ) from None
    os.ftruncate(fd, 0)
    os.pwrite(fd, str(os.getpid()).encode(), 0)
    return fd


class ExecutionRefused(ValueError):
    """Raised when a caller tries to execute something the gateway did not approve."""


class _ExitMarks:
    """What the journal says about one exit ref, for ``_settle_ended_exits`` (in memory, rebuilt
    from the journal after a start; see ``ExecutionCoordinator._refresh_exit_marks``).

    ``events``: the marker events seen. ``skipped``: the PROTECTIVE_STOP_NOT_REPLACED reasons
    already journaled. ``pending``: submitted attempts whose outcome no broker evidence has shown
    yet (SUBMIT opens one; its ACK, a definite SUBMIT_ERROR, an adoption from the broker or an
    operator settlement closes it; EXIT_STATE_UNKNOWN reopens one). ``inferred_absent``: an
    attempt was concluded absent from no-trace lookups only (NO_TRACE_AT_BROKER while one was
    pending); only an operator settlement clears it (which in practice it cannot once the exit
    has ended: ``settle_intent`` takes only an UNRESOLVED intent).

    Default mode, review R2-1: ``replaced`` counts the stops placed again for this exit
    (PROTECTIVE_STOP_REPLACE_SUBMIT), ``owed`` says the idea's stop was cancelled for it
    (EXIT_STOP_CANCELLED) after the last of them, ``revived`` and ``ended_again`` count the times
    it was seen working after its end (EXIT_SEEN_AFTER_ITS_END) and then had that end confirmed
    (EXIT_ENDED_AGAIN: its own fill or a confirmed cancel, review S1), ``cancels`` the cancels the
    bot asked to confirm such an end (EXIT_REVIVED_CANCEL_REQUESTED).

    Default mode, review S2: ``resend_cancels`` counts the cancels asked before a resend
    (RESEND_CANCEL_REQUESTED); ``surplus_cancels`` the cancels asked of an order under this ref
    listed working beside a flat idea, after the exit filled, or beside a second order under the
    ref (SURPLUS_EXIT_CANCEL_REQUESTED), ``surplus_ids`` the broker's ids of the orders listed
    then (their end is the evidence that resolves an unconfirmed cancel). EXIT_NOT_RESENT and
    SURPLUS_EXIT_ORDER are kept in ``events`` (each said once). ``unsent_since_cancel``: a cancel
    before a resend was asked and no resend followed it (NO_TRACE_AT_BROKER clears it): if the
    exit then ends unfilled, the publisher's exit was not carried out (EXIT_FOUND_BEFORE_RESEND).
    SURPLUS_EXIT_CANCELLED is broker evidence for every attempt only when it confirmed the end of
    at least as many orders as the exit had submissions (its ``every_submission``).
    ``not_resent_why``: why the exit was held back for good (EXIT_NOT_RESENT's reason: the budget
    spent, a revived exit, or the cancel bound), so its record can be opened again with the true
    text after a re-hidden adoption (review round 2, S2).

    Round 3: ``settled`` (its last OPERATOR_SETTLEMENT declared it NOT_AT_BROKER or CANCELLED) and
    ``proven`` (SETTLED_EXIT_END_PROVEN since: the broker's records proved its end), for the
    owner's settlement rule (review B2); ``surplus_left`` the remaining journaled on its last
    surplus row (SURPLUS_EXIT_ORDER, _CANCEL_REQUESTED or _NOT_CANCELLED), counted while its
    cancel is unconfirmed even when the exit itself has filled (review S-B)."""

    EVENTS = ("EXIT_STOP_CANCELLED", "PROTECTIVE_STOP_REPLACE_SUBMIT", "EXIT_EXPIRY_CANCEL_REQUESTED",
              "PROTECTIVE_STOP_NOT_REPLACED", "SUBMIT", "ACK", SUBMIT_ERROR, "ADOPTED_FROM_BROKER",
              "OPERATOR_SETTLEMENT", "NO_TRACE_AT_BROKER", "EXIT_STATE_UNKNOWN",
              EXIT_SEEN_AFTER_ITS_END, EXIT_ENDED_AGAIN, EXIT_REVIVED_CANCEL_REQUESTED,
              RESEND_CANCEL_REQUESTED, EXIT_NOT_RESENT, SURPLUS_EXIT_ORDER,
              SURPLUS_EXIT_CANCEL_REQUESTED, SURPLUS_EXIT_CANCELLED, SURPLUS_EXIT_NOT_CANCELLED,
              SETTLED_EXIT_END_PROVEN, RESEND_CANCEL_RESULT, EXIT_REPLACEMENT_RECORDED,
              EXIT_REPLACEMENT_NOT_SENT, ATTESTED_EXIT_RELEASED)
    __slots__ = ("cancel_answer", "cancels", "ended_again", "events", "idea", "inferred_absent",
                 "not_resent_why", "not_sent", "owed", "pending", "proven", "replaced",
                 "replacement", "resend_cancels", "revived", "settled", "skipped",
                 "surplus_cancels", "surplus_ids", "surplus_left", "unsent_since_cancel")

    def __init__(self, idea: str | None):
        self.idea = idea
        self.events: set[str] = set()
        self.skipped: set[str] = set()
        self.pending = 0
        self.inferred_absent = False
        self.replaced = self.revived = self.ended_again = self.cancels = 0
        self.resend_cancels = self.surplus_cancels = 0
        self.surplus_ids: tuple[str, ...] = ()
        self.owed = False
        self.unsent_since_cancel = False
        self.not_resent_why: str | None = None
        self.settled = self.proven = False
        self.surplus_left = 0
        # Rule R: the last answer to a cancel asked before a resend (for the record's text); a
        # replacement recorded for this exit (EXIT_REPLACEMENT_RECORDED); the decision that none
        # is sent (EXIT_REPLACEMENT_NOT_SENT).
        self.cancel_answer: str | None = None
        self.replacement = self.not_sent = False

    def may_restore(self) -> bool:
        """The idea's stop is owed by this exit and may be placed again: once after the exit
        ended (as before; ``replaced == 0``), then once after each end that followed a revival,
        for at most STOP_RESTORES_AFTER_REVIVAL such ends. Without a revival this is exactly
        "EXIT_STOP_CANCELLED seen and no PROTECTIVE_STOP_REPLACE_SUBMIT" (the bounded mode never
        revives an exit)."""
        return self.owed and self.replaced <= self.ended_again <= STOP_RESTORES_AFTER_REVIVAL

    def add(self, e) -> None:
        if e.event == "EXIT_STOP_CANCELLED":
            self.owed = True
        elif e.event == "PROTECTIVE_STOP_REPLACE_SUBMIT":
            self.replaced += 1
            self.owed = False
        elif e.event == EXIT_SEEN_AFTER_ITS_END:
            self.revived += 1
        elif e.event == EXIT_ENDED_AGAIN:
            self.ended_again += 1
        elif e.event == EXIT_REVIVED_CANCEL_REQUESTED:
            self.cancels += 1
        elif e.event == RESEND_CANCEL_REQUESTED:
            self.resend_cancels += 1
            self.unsent_since_cancel = True
        elif e.event == EXIT_NOT_RESENT:
            self.not_resent_why = e.detail.get("why")
        elif e.event == RESEND_CANCEL_RESULT:
            self.cancel_answer = e.detail.get("answer")
        elif e.event == EXIT_REPLACEMENT_RECORDED:
            self.replacement = True
        elif e.event == EXIT_REPLACEMENT_NOT_SENT:
            self.not_sent = True
        elif e.event == ATTESTED_EXIT_RELEASED:
            # The release (the owner's decision 61, point 3): once a normal cycle releases an
            # attested exit, no attempt of it is pending any more and its stop may come back
            # (``_restore_stop``), exactly as after an operator settlement.
            self.pending, self.inferred_absent = 0, False
        elif e.event == SURPLUS_EXIT_CANCEL_REQUESTED:
            self.surplus_cancels += 1
            self.surplus_ids = tuple(e.detail.get("broker_order_ids") or ())
            self.surplus_left = int(e.detail.get("remaining") or 0)
        elif e.event == SURPLUS_EXIT_NOT_CANCELLED:
            self.surplus_ids = tuple(e.detail.get("broker_order_ids") or ())
            self.surplus_left = int(e.detail.get("remaining") or 0)
        elif e.event == SURPLUS_EXIT_ORDER:
            self.surplus_left = int(e.detail.get("remaining") or 0)
        elif e.event == SETTLED_EXIT_END_PROVEN:
            self.proven = True
        elif e.event == SURPLUS_EXIT_CANCELLED:
            if e.detail.get("every_submission"):
                # As many orders under the ref as the exit had submissions were confirmed ended
                # (unlisted, each in the completed orders by its broker id): broker evidence for
                # every attempt, as an adoption is (review S2).
                self.pending, self.inferred_absent = 0, False
        elif e.event == "PROTECTIVE_STOP_NOT_REPLACED":
            self.skipped.add(e.detail.get("key") or e.detail.get("reason"))
        elif e.event == "SUBMIT":
            self.pending += 1
        elif e.event in ("ACK", SUBMIT_ERROR):
            self.pending = max(self.pending - 1, 0)
        elif e.event == "ADOPTED_FROM_BROKER":
            self.pending = 0
        elif e.event == "OPERATOR_SETTLEMENT":
            self.pending, self.inferred_absent = 0, False
            self.settled = e.detail.get("outcome") in ("NOT_AT_BROKER", "CANCELLED")
            self.proven = False
        elif e.event == "NO_TRACE_AT_BROKER":
            if self.pending:
                self.inferred_absent = True
            self.pending = 0
            self.unsent_since_cancel = False
        elif e.event == "EXIT_STATE_UNKNOWN":
            self.pending = max(self.pending, 1)
        self.events.add(e.event)


class ExecutionCoordinator:
    def __init__(
        self,
        broker: Broker,
        store_path: str | Path,
        policy: MockPolicy | None = None,
        config: ExecutionConfig | None = None,
        clock: Callable[[], datetime] | None = None,
    ):
        self.broker = broker
        self._lock_fd: int | None = _lock_store(Path(store_path))
        self.store = ExecutionStore(store_path)
        self.policy = policy or MockPolicy()
        self.config = config or ExecutionConfig()
        self.clock = clock or (lambda: datetime.now(UTC))
        # Review N1: per contract, the consecutive successful position reads that differ from the
        # ledger, as (time, net). In memory: a restart, a failed read or agreement restarts it.
        self._position_runs: dict[str, list[tuple[datetime, int]]] = {}
        # The journal rows the ended-exit settlement needs, read incrementally by seq (review
        # SHOULD FIX 2): per exit ref, its marker events, skip reasons and unknown-outcome history
        # (``_ExitMarks``). Rebuilt from the journal by the first sync after a start.
        self._exit_marks: dict[str, _ExitMarks] = {}
        self._exit_marks_seq = 0
        # Review R2-1 / S1 (default mode): the exit refs seen working after their end whose end
        # is not confirmed since (derived from the marks), and per such ref the times of the
        # current run of counted reads showing it ended (in memory: a read showing it working or
        # a restart restarts it; a failed sync neither counts nor restarts it, review C3).
        self._revived_refs: set[str] = set()
        self._ended_reads: dict[str, list[datetime]] = {}
        # The owner's settlement rule (default mode): per contract, the consecutive successful
        # position reads of one same value, as (time, net), whatever the ledger says (in memory:
        # a different value, a failed read or a restart starts it again).
        self._held_runs: dict[str, list[tuple[datetime, int]]] = {}
        # Correction 1, item 4: the order refs of the unfinished declarations an earlier version
        # wrote (``_earlier_declarations``, every sync): their executions are not applied.
        self._held_declared: set[str] = set()
        # Correction 1: the store's per-order invariant is checked once per process, at its
        # first sync (``_check_order_fills``).
        self._fills_checked = False
        # Review S2 (default mode): the exit refs whose last surplus cancel is not confirmed yet
        # (derived from the marks, so rebuilt after a start).
        self._surplus_unconfirmed: set[str] = set()
        # Round 3, review B2 (default mode): the refs settled NOT_AT_BROKER or CANCELLED whose end
        # the broker has not proven yet (derived from the marks); the withheld record's current
        # text per ref (so it is rewritten only when its condition changes); and, during a sync's
        # protection phase, the open unconfirmed-cancel records read once for every idea.
        self._settled_open: set[str] = set()
        self._withheld_text: dict[str, str] = {}
        self._live_records: list[tuple[str, str | None, str | None]] | None = None
        # Rule R (default mode, in memory): the replacements the last sync proved due, as (the
        # ended exit's ref, quantity), sent by ``recover`` after that sync; the exits whose
        # replacement question is closed for good (filled, or decided); per idea, what the bot's
        # own working stop covered at the last protection check (None: not checked since, e.g.
        # the broker was unreadable); the stops the upkeep cut for want of broker cover (stop ref
        # -> idea), read incrementally from the journal.
        self._due_replacements: list[tuple[str, int]] = []
        self._replacement_closed: set[str] = set()
        self._stop_cover: dict[str, int] = {}
        # Acceptance N-1 (default mode, the alert's text only): per idea, what its protective
        # orders listed at the last protection check may still sell (a bracket once).
        self._protective_cover: dict[str, int] = {}
        self._cut_stops: dict[str, str] = {}
        self._cut_seq = 0
        # Risk gates (tradingbot.risk): each mapped family's risk terms, and the owner's per-unit
        # initial margin by execution symbol, set by the runtime from the mapping. Read only
        # under a [risk] table (``policy.risk``).
        self.risk_families: dict[str, FamilyRiskTerms] = {}
        self.risk_margin_by_symbol: dict[str, Decimal] = {}

    # ================================================================== public API

    def close(self) -> None:
        """Release the store lock (process exit releases it too)."""
        if self._lock_fd is not None:
            fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            os.close(self._lock_fd)
            self._lock_fd = None

    def __del__(self):
        with contextlib.suppress(Exception):  # interpreter shutdown
            self.close()

    def halted(self) -> bool:
        return self.config.halt_file.exists()

    def ledger(self) -> list[LedgerPosition]:
        return self.store.positions()

    def intent(self, order_ref: str) -> Intent | None:
        return self.store.intent(order_ref)

    def opposite_idea(
        self, instrument: Instrument, side: PositionSide, staged=()
    ) -> str | None:
        """The id of an open (or pending) idea on the other side of ``side`` in the same contract,
        from the follower ledger (by contract key) and from ``staged`` replay ideas that are not
        yet in the ledger (by symbol and asset class: conservative); None when there is none."""
        contract, _ = self._resolve_contract(instrument)
        key = contract.contract_key if contract is not None else None
        ledger = self.store.positions()
        for p in ledger:
            if p.position_side == side or not (p.quantity > 0 or p.status == "PENDING"):
                continue
            if key is not None and p.contract_key is not None:
                if p.contract_key == key:
                    return p.idea_id
            elif p.symbol == instrument.symbol and p.asset_class == instrument.asset_class:
                return p.idea_id
        known = {p.idea_id for p in ledger}
        for i in staged:
            if (
                i.idea_id not in known
                and i.position_side != side
                and i.quantity > 0
                and i.status not in ("CLOSED", "REVERSED", "NOT_FILLED")
                and i.symbol == instrument.symbol
                and i.asset_class == instrument.asset_class
            ):
                return i.idea_id
        return None

    def _contract_for(self, intent: Intent) -> tuple[ContractRef | None, str | None]:
        """The intent's recorded contract; an intent recorded before round 2 is resolved again."""
        contract = _contract_from(intent.contract)
        if contract is not None:
            return contract, None
        pos = self.store.position(intent.idea_id)
        if pos is None:
            return None, "IDEA_UNKNOWN"
        return self._resolve_contract(Instrument(asset_class=pos.asset_class, symbol=intent.symbol))

    def _key_of(self, symbol: str, asset_class, contract_key: str | None) -> str:
        """A row's contract key; rows written before round 2 are resolved by symbol once."""
        if contract_key:
            return contract_key
        contract, _ = self._resolve_contract(Instrument(asset_class=asset_class, symbol=symbol))
        return contract.contract_key if contract is not None else f"SYMBOL:{symbol}"

    def intent_for(self, source: ReplaySource, action: TradeAction) -> Intent | None:
        return self.store.intent(order_ref_for(source.source_id, source.revision, action.action_id))

    def execute(
        self,
        source: ReplaySource,
        action: TradeAction,
        gate: GateDecision,
        *,
        now: datetime | None = None,
    ) -> ExecutionOutcome:
        """Execute one gateway-approved action. Idempotent per (source_id, revision, action_id)."""
        if gate.status != "APPROVE":
            raise ExecutionRefused(f"gate decision {gate.status} cannot reach the broker")
        now = now or self.clock()
        ref = order_ref_for(source.source_id, source.revision, action.action_id)
        existing = self.store.intent(ref)
        if existing is not None:
            if existing.state in UNRESOLVED_STATES:
                self._resolve(existing)
            else:
                self.sync()
            self.store.log(
                self.clock(),
                "DUPLICATE_DELIVERY",
                order_ref=ref,
                idea_id=existing.idea_id,
                detail="intent already on record; no new order",
                state=existing.state.value,
            )
            return self._outcome(ref, duplicate=True)
        synced = self.sync()
        account = self.broker.account_id()
        if self.config.expected_account and account != self.config.expected_account:
            return self._refuse(
                source, action, gate, ref, account, ["BROKER_ACCOUNT_MISMATCH"], now
            )
        if action.action in (Action.OPEN, Action.ADD) and (
            not synced or self._broker_state_unknown()
        ):
            # Review F1: a stale ledger never authorizes new exposure.
            return self._refuse(source, action, gate, ref, account, [BROKER_UNREADABLE], now)
        if action.action == Action.OPEN:
            return self._open(source, action, gate, ref, account, now)
        if action.action == Action.ADD:
            return self._add(source, action, gate, ref, account, now)
        if action.action in (Action.REDUCE, Action.CLOSE):
            return self._exit(source, action, gate, ref, account, now)
        if action.action == Action.MODIFY:
            return self._modify(source, action, gate, ref, account, now)
        return self._refuse(source, action, gate, ref, account, ["ACTION_NOT_EXECUTABLE"], now)

    def reconcile(self, now: datetime | None = None):
        """Read-only comparison of the ledger with the broker (see reconcile.py)."""
        from tradingbot.execution.reconcile import reconcile

        return reconcile(
            self.store,
            self.broker,
            now=now or self.clock(),
            stuck_after_seconds=self.config.stuck_after_seconds,
        )

    def recover(self) -> list[ExecutionOutcome]:
        """After a restart (or any time): resolve every intent of unknown outcome, then sync."""
        out = []
        for intent in self.store.intents(UNRESOLVED_STATES):
            # Journaled when the intent's state changes, not on every cycle while it is stuck.
            last = next(
                (
                    e
                    for e in reversed(self.store.journal(intent.order_ref))
                    if e.event == "RECOVERY_LOOKUP"
                ),
                None,
            )
            seen = {"state": intent.state.value, "attempts": intent.attempts}
            if last is None or {k: last.detail.get(k) for k in seen} != seen:
                self.store.log(
                    self.clock(),
                    "RECOVERY_LOOKUP",
                    order_ref=intent.order_ref,
                    idea_id=intent.idea_id,
                    **seen,
                )
            self._resolve(intent)
            out.append(self._outcome(intent.order_ref))
        if not self.sync():
            # Never swallowed (review F1): the caller must not act on a ledger it cannot verify.
            raise BrokerUnreadable("broker state could not be read; recovery incomplete")
        if self.config.exit_validity_seconds is None:
            # Rule R (default mode): the replacements this cycle's last sync proved due, then the
            # one alert for held shares without a working stop, so that it holds after every
            # completed reconciliation cycle.
            self._send_due_replacements()
            self._alert_without_stop()
        return out

    def sync(self, *, _rerun: bool = True, record_only: bool = False) -> bool:
        """Apply new broker fills to the ledger, refresh working orders, keep protection sized.
        Returns False when the broker could not be read (nothing is changed then).
        ``record_only``: read the broker and record what it shows (fills, order states,
        contradictions) but send, amend and cancel nothing; protective upkeep and housekeeping
        cancels are left to the next normal sync (an operator settlement uses this)."""
        now = self.clock()
        self._due_replacements = []  # proven again by this sync, or not at all
        if not self._fills_checked:
            self._check_order_fills(now)
        try:
            fills = self.broker.executions()
            open_orders = self.broker.open_orders()
            # Every read the coordinator depends on must succeed (F1). Completed orders are the
            # only evidence of an order that has left the working set (it is never inferred).
            completed = self.broker.completed_orders(
                since=now - timedelta(seconds=self.config.lookup_horizon_seconds)
            )
            positions_read = self.broker.positions()
        except BrokerError as exc:
            # Review C3: a failed sync neither counts as a read of a revived exit nor restarts
            # the count (it is evidence of neither); only a read that lists it working does.
            self._broker_unreadable("sync", exc)
            return False
        if self.store.resolve_exceptions(now, BROKER_STATE_UNKNOWN, idea_id=None):
            self.store.log(now, "BROKER_STATE_RESTORED", rule="full broker sync succeeded")
        for key in list(self._held_runs):  # this read joins each watched contract's run
            self._note_held(key, sum(p.quantity for p in positions_read
                                     if p.contract.contract_key == key), now)
        ours = {o.order_ref: o for o in self.store.orders()}
        touched: set[str] = set()
        # An earlier version's unfinished declaration: its order's executions wait (item 4).
        self._held_declared = self._earlier_declarations(fills, open_orders, positions_read, now)
        for f in fills:
            row = ours.get(f.order_ref)
            if row is None or self.store.has_fill(f.exec_id) or f.order_ref in self._held_declared:
                continue
            replaced: list[tuple[str, int]] = []
            pos = self.store.apply_fill(
                exec_id=f.exec_id,
                order=row,
                quantity=f.quantity,
                price=f.price,
                executed_at=f.executed_at,
                at=now,
                replacements=replaced,
            )
            if pos is not None:
                touched.add(row.idea_id)
                # Correction 1: when the execution replaced a declaration still counted, the row
                # says what moved the ledger and what was replaced (and which declaration).
                part = sum(q for _, q in replaced)
                self.store.log(
                    now,
                    "FILL",
                    order_ref=row.order_ref,
                    idea_id=row.idea_id,
                    role=row.role.value,
                    side=f.side.value,
                    quantity=f.quantity,
                    price=str(f.price),
                    exec_id=f.exec_id,
                    ledger_quantity=pos.quantity,
                    **({"moved": f.quantity - part, "replaced": part,
                        "declared_exec_ids": [i for i, _ in replaced]} if replaced else {}),
                )
        self._refresh_orders(open_orders, now, completed)
        touched |= self._ended_exits_seen_working(open_orders, now)
        self._lift_exit_while_entry_unknown(now)
        touched |= self._settlement_contradictions(open_orders, fills, completed, now)
        touched |= self._declared_fill_evidence(completed, now, open_orders, positions_read)
        if record_only:
            return True
        asked = self._cancel_stopped_out_entries(open_orders)
        expired = self._cancel_expired_entries(open_orders, now) if _rerun else []
        asked |= bool(expired)
        if _rerun and self._cancel_expired_exits(open_orders, now):
            asked = True
        if _rerun and self._cancel_revived_exits(now):
            asked = True
        if _rerun and self._cancel_surplus_exits(open_orders, completed, ours, now,
                                                  positions_read):
            asked = True
        if _rerun and self.halted() and self._cancel_entries_for_halt(open_orders):
            asked = True
        if asked and _rerun:
            # Risk-reducing: re-read once so a fill that beat the cancel is applied and covered.
            synced = self.sync(_rerun=False)
            self._stamp_cancelled(expired, ENTRY_EXPIRED_UNFILLED)
            return synced
        # After the fills and order states above: an exit that ended without flattening its idea
        # gives the idea its stop back (bounded mode: also an exit ended on its expiry cancel is
        # stamped), before protection is checked below. Both exit modes.
        if self.config.exit_validity_seconds is None:
            self._live_records = self.store.open_exception_refs(LIVE_RECORD_KINDS)
        try:
            self._settle_ended_exits(open_orders, completed, positions_read)
            if self.config.exit_validity_seconds is None:
                self._return_cut_stops(open_orders, completed, positions_read)
            positions = {p.idea_id: p for p in self.store.positions()}
            for idea_id in sorted(
                touched | {i for i, p in positions.items() if p.status in ("OPEN", "PENDING")}
            ):
                self._maintain_protection(idea_id)
            if self.config.exit_validity_seconds is None:
                self._evaluate_replacements(open_orders, completed, positions_read)
        finally:
            self._live_records = None
        return True

    def _cancel_stopped_out_entries(self, open_orders: list[BrokerOrder]) -> bool:
        """Review F2: once a protective stop has filled for an idea, or the idea is closed, no
        remainder of its entry or add orders may keep working (it would later fill with no stop).
        Each is cancelled and the cancel confirmed at the broker; an unconfirmed cancel opens
        ENTRY_REMAINDER_NOT_CANCELLED, which blocks new exposure in the instrument. Returns True
        when a cancel was requested."""
        stopped = {
            f["idea_id"]
            for f in self.store.fills()
            if f["role"] in (Role.STOP.value, Role.BACKSTOP.value)
        }
        stopped |= {
            p.idea_id for p in self.store.positions() if p.status in ("CLOSED", "REVERSED")
        }
        if not stopped:
            return False
        working = {o.order_ref for o in open_orders}
        remainder: dict[str, list[str]] = {}
        for r in self.store.orders():
            if r.role == Role.ENTRY and r.idea_id in stopped and r.order_ref in working:
                remainder.setdefault(r.idea_id, []).append(r.order_ref)
        now = self.clock()
        for idea in sorted(stopped - set(remainder)):
            self.store.resolve_exceptions(now, ENTRY_REMAINDER_NOT_CANCELLED, idea_id=idea)
        for idea, refs in sorted(remainder.items()):
            for ref in refs:
                self._cancel_entry_or_block(
                    ref, idea, "idea stopped out: entry remainder", "ENTRY_REMAINDER_CANCELLED",
                    "a stopped-out or closed idea keeps no working entry or add",
                    f"{ref} is still working after {idea} was stopped out or closed and its "
                    "cancel was not confirmed; new exposure in this instrument is blocked",
                )
        return bool(remainder)

    def _cancel_entry_or_block(
        self, ref: str, idea: str, reason: str, event: str, rule: str, detail: str
    ) -> bool:
        """Cancel one working entry or add and confirm it at the broker (``_cancel_confirmed``).
        Confirmed: journaled as ``event``. Not confirmed: ENTRY_REMAINDER_NOT_CANCELLED is opened,
        which blocks new exposure in the instrument until a later sync confirms the cancel."""
        if self._cancel_confirmed(ref, idea, reason):
            self.store.log(self.clock(), event, order_ref=ref, idea_id=idea, rule=rule)
            return True
        if self.store.raise_exception(
            self.clock(), ENTRY_REMAINDER_NOT_CANCELLED, detail, idea_id=idea, order_ref=ref
        ):
            self.store.log(self.clock(), ENTRY_REMAINDER_NOT_CANCELLED, order_ref=ref, idea_id=idea)
        return False

    def _entry_validity_seconds(self, intent: Intent) -> float:
        """How long after its source post an entry or add may keep working: the execution
        ``max_intent_age_seconds``; for an anchored entry the smaller of that and the anchor's
        signal-age limit (the limits that allowed it to be sent)."""
        limit = float(self.config.max_intent_age_seconds)
        plan = _plan_of(intent.plan)
        if _anchored_limit(plan) is not None and finite_positive(
            plan.anchor_max_signal_age_seconds
        ):
            limit = min(limit, float(plan.anchor_max_signal_age_seconds))
        return limit

    def _cancel_expired_entries(self, open_orders: list[BrokerOrder], now: datetime) -> list[str]:
        """The life of an entry order (lead's decision, 12 Nov 2026): an OPEN or ADD that is still
        working (wholly or partly unfilled) once its source post is older than
        ``_entry_validity_seconds`` (measured from the post's publication, service clock; the limit
        itself is still valid) is cancelled and confirmed. Only the remainder goes: a partial fill
        keeps its position and its protection, sized by ``_maintain_protection``. Never resent,
        never re-priced. An unconfirmed cancel opens ENTRY_REMAINDER_NOT_CANCELLED (the instrument
        is blocked) and is retried at the next sync. Returns the refs whose cancel was confirmed."""
        working = {o.order_ref for o in open_orders}
        done = []
        for intent in self.store.intents(frozenset({IntentState.WORKING})):
            if intent.action not in (Action.OPEN, Action.ADD) or intent.order_ref not in working:
                continue
            published = intent.source_published_at or intent.created_at
            age = (now - published).total_seconds()
            limit = self._entry_validity_seconds(intent)
            if age <= limit:
                continue
            if self._cancel_entry_or_block(
                intent.order_ref, intent.idea_id, "entry expired unfilled", ENTRY_EXPIRED_UNFILLED,
                f"an entry never outlives its signal: {age:.0f} s > {limit:g} s",
                f"{intent.order_ref} is still working {age:.0f} s after its post (limit "
                f"{limit:g} s) and its cancel was not confirmed; new exposure in this instrument "
                "is blocked",
            ):
                done.append(intent.order_ref)
        self._lift_entry_blocks(working - set(done))
        return done

    # ------------------------------------------------------------------ the bounded life of an exit

    def _cancel_expired_exits(self, open_orders: list[BrokerOrder], now: datetime) -> bool:
        """``exit_validity_seconds`` (owner's decision, 13 Nov 2026): a REDUCE / CLOSE still working
        longer than that since it was last sent (service clock) is cancelled and the cancel
        confirmed at the broker (``_cancel_confirmed``: gone from the working orders and terminal in
        the completed orders). Unconfirmed: EXIT_CANCEL_UNCONFIRMED is opened and the cancel is
        asked again at the next sync; nothing else is sent for the idea (the exit still counts as
        committed, so no stop works beside it). Never resent, never re-priced. Returns True when a
        cancel was asked (the caller then re-reads, so a fill that beat the cancel is applied)."""
        limit = self.config.exit_validity_seconds
        if limit is None:
            return False
        working = {o.order_ref for o in open_orders}
        asked = False
        for intent in self.store.intents(frozenset({IntentState.WORKING})):
            if intent.action not in (Action.REDUCE, Action.CLOSE) or intent.order_ref not in working:
                continue
            age = (now - (intent.submitted_at or intent.created_at)).total_seconds()
            if age <= limit:
                continue
            asked = True
            ref, idea = intent.order_ref, intent.idea_id
            self.store.log(now, "EXIT_EXPIRY_CANCEL_REQUESTED", order_ref=ref, idea_id=idea,
                           seconds_working=round(age, 3), limit=limit,
                           rule="an exit never outlives its validity: cancelled, confirmed")
            if self._cancel_confirmed(ref, idea, "exit expired unfilled"):
                self.store.log(self.clock(), "EXIT_EXPIRED_CANCEL_CONFIRMED", order_ref=ref,
                               idea_id=idea)
                continue
            if self.store.raise_exception(
                self.clock(), EXIT_CANCEL_UNCONFIRMED,
                f"{intent.action.value} {intent.quantity} ({ref}) outlived its {limit:g} s validity "
                "and its cancel was not confirmed: it may still be working or may have filled. "
                "Nothing is placed for this idea (no protective stop beside it, no other exit); it "
                "resolves on broker evidence only.",
                idea_id=idea, order_ref=ref,
            ):
                self.store.log(self.clock(), EXIT_CANCEL_UNCONFIRMED, order_ref=ref, idea_id=idea)
        return asked

    def _settle_ended_exits(self, open_orders: list[BrokerOrder] | None = None,
                            completed: list[BrokerOrder] | None = None,
                            positions_read: list | None = None) -> None:
        """Both exit modes, every sync, after the fills and order states are applied.

        1. Bounded mode only (no exit is cancelled for its expiry otherwise): every exit whose
           expiry cancel was asked and that is terminal now by broker evidence:
           EXIT_CANCEL_UNCONFIRMED is closed; a CANCELLED one (nothing or part filled) takes the
           public reason EXIT_UNFILLED_CANCELLED.
        2. Every exit that ENDED (cancelled, filled, rejected, refused or halted) after its netting
           cancelled the idea's stop (journal EXIT_STOP_CANCELLED) gives the idea its stop back:
           ``_restore_stop`` places it again, once per exit, when the idea still holds a position
           (default mode: once more after each confirmed end that follows a revival, at most
           STOP_RESTORES_AFTER_REVIVAL times; see ``_ExitMarks.may_restore``,
           ``_revived_exits_ended`` and ``_cancel_revived_exits``).
           Nothing is placed while any exit of the idea is working, recorded, unresolved or of
           unknown outcome (``_restore_stop`` and the open-exception check here). In the default
           mode an exit of unknown outcome stays UNRESOLVED until it is adopted, resent or
           settled, so it counts as live throughout (``committed_exit_quantity``)."""
        terminal = frozenset({IntentState.CANCELLED, IntentState.FILLED, IntentState.REJECTED,
                              IntentState.REFUSED, IntentState.HALTED})
        now = self.clock()
        unknown = {e.idea_id for e in self.store.exceptions(open_only=True)
                   if e.kind in (EXIT_CANCEL_UNCONFIRMED, EXIT_OUTCOME_UNKNOWN,
                                 SURPLUS_EXIT_CANCEL_UNCONFIRMED)}
        # Review SHOULD FIX 2: only the exits that can still owe something are read. Step 1 needs
        # the exits whose expiry cancel was asked (bounded mode only); step 2 the marked exits that
        # have not had their stop placed again, of an idea that holds a position (or whose
        # EXIT_FILLS_NOT_APPLIED is open: _restore_stop resolves it once the idea is flat). Any
        # other exit would be a no-op here, exactly as when every terminal exit was visited.
        marks = self._refresh_exit_marks()
        holding = {p.idea_id for p in self.store.positions() if p.quantity > 0}
        holding |= {e.idea_id for e in self.store.exceptions(open_only=True)
                    if e.kind == EXIT_FILLS_NOT_APPLIED}
        if self._settled_open and open_orders is not None \
                and self.config.exit_validity_seconds is None:
            self._prove_settled_exits(open_orders, completed or [], positions_read or [], marks)
            marks = self._refresh_exit_marks()
        # A settled exit whose end is not proven yet places nothing (the owner's settlement rule).
        refs = {r for r, m in marks.items() if "EXIT_EXPIRY_CANCEL_REQUESTED" in m.events
                or (m.may_restore() and m.idea in holding)} - self._settled_open
        for intent in self.store.intents_for(refs):
            if intent.state not in terminal or intent.action not in (Action.REDUCE, Action.CLOSE):
                continue
            events = marks[intent.order_ref].events
            if "EXIT_EXPIRY_CANCEL_REQUESTED" in events:
                if self.store.resolve_exceptions(now, EXIT_CANCEL_UNCONFIRMED,
                                                 idea_id=intent.idea_id,
                                                 order_ref=intent.order_ref):
                    self.store.log(now, "EXIT_CANCEL_SETTLED", order_ref=intent.order_ref,
                                   idea_id=intent.idea_id, state=intent.state.value)
                    unknown = {e.idea_id for e in self.store.exceptions(open_only=True)
                               if e.kind in (EXIT_CANCEL_UNCONFIRMED, EXIT_OUTCOME_UNKNOWN,
                                             SURPLUS_EXIT_CANCEL_UNCONFIRMED)}
                if intent.state == IntentState.CANCELLED \
                        and EXIT_UNFILLED_CANCELLED not in intent.reasons:
                    self.store.set_state(intent.order_ref, intent.state, now,
                                         reasons=[*intent.reasons, EXIT_UNFILLED_CANCELLED])
                    self.store.log(now, EXIT_UNFILLED_CANCELLED, order_ref=intent.order_ref,
                                   idea_id=intent.idea_id,
                                   filled=self.store.filled_quantity(intent.order_ref))
            if intent.state == IntentState.FILLED:
                continue  # review B1 (a): never a stop again after an exit reported FILLED
            m = marks[intent.order_ref]
            if m.may_restore() and intent.idea_id not in unknown:
                self._restore_stop(intent)

    def _ended_exits_seen_working(self, open_orders: list[BrokerOrder], now: datetime) -> set[str]:
        """Default exit mode, review SHOULD FIX 1 (second line): an exit that had ended and had its
        stop placed again, now seen working under its own ref, is live again: the intent takes the
        broker's state (WORKING), so it counts as committed and ``_maintain_protection`` sizes the
        stop placed again beside it (cancelled when everything held is committed). Only the
        exits whose stop was placed again are looked at (the others are as before this change).
        Returns the ideas touched.

        Review R2-1 / S1: first, every exit seen working after its end is watched
        (``_revived_exits_ended``: reads showing it ended are counted, a fill ends it). Each revival is journaled (with its record) while
        the exit has not passed its bound (``_ExitMarks.ended_again`` at most
        STOP_RESTORES_AFTER_REVIVAL); beyond it the exit still counts as working whenever the
        broker shows it working, but nothing more is journaled or raised for its flips."""
        if self.config.exit_validity_seconds is not None:
            return set()
        self._revived_exits_ended(open_orders, now)
        marks = self._refresh_exit_marks()
        seen = {o.order_ref: o for o in open_orders if o.order_ref in marks
                and "PROTECTIVE_STOP_REPLACE_SUBMIT" in marks[o.order_ref].events}
        touched: set[str] = set()
        for intent in self.store.intents_for(set(seen)):
            if intent.action not in (Action.REDUCE, Action.CLOSE) \
                    or intent.state in UNRESOLVED_STATES | {IntentState.WORKING} \
                    or any(r in SETTLED_WITHOUT_FILL_REASONS for r in intent.reasons):
                continue  # an operator-settled one: _settlement_contradictions decides it
            if self._surplus_reason(intent, [seen[intent.order_ref]]) is not None:
                # Review S2 / D1: never revived when it has filled (by another submission under
                # its ref) or its idea is flat, whatever the listed order has left: such an order
                # is cancelled instead (``_cancel_surplus_exits``; one with nothing left cannot
                # fill and is only not revived).
                continue
            o, m = seen[intent.order_ref], marks[intent.order_ref]
            reasons = intent.reasons if EXIT_SEEN_AFTER_ITS_END in intent.reasons \
                else [*intent.reasons, EXIT_SEEN_AFTER_ITS_END]
            self.store.set_state(intent.order_ref, IntentState.WORKING, now,
                                 broker_status=o.status.value, reasons=reasons)
            touched.add(intent.idea_id)
            if m.ended_again > STOP_RESTORES_AFTER_REVIVAL:
                continue  # beyond the bound: its record (``_revived_exits_ended``) says so
            detail = (f"{intent.action.value} {intent.quantity} ({intent.order_ref}) had ended "
                      f"{intent.state.value} and its stop was placed again; then the broker showed "
                      f"it working ({o.status.value}, {o.remaining} left). While the broker shows "
                      "it working it counts as committed and the stop is sized beside it. No stop "
                      "is placed again for it until its end is confirmed: once the broker has "
                      f"shown it ended on {self.config.exit_no_trace_lookups} reads over "
                      f"{self.config.settle_seconds:g} s, the bot cancels it and confirms the "
                      "cancel first. Check the order at the broker; resolves when its end is "
                      "confirmed or the idea is flat.")
            if self.store.raise_exception(now, EXIT_SEEN_AFTER_ITS_END, detail,
                                          idea_id=intent.idea_id, order_ref=intent.order_ref):
                self.store.log(now, EXIT_SEEN_AFTER_ITS_END, order_ref=intent.order_ref,
                               idea_id=intent.idea_id, ended=intent.state.value,
                               broker_status=o.status.value, remaining=o.remaining,
                               rule="an ended exit seen working again is live: never a stop beside "
                               "it beyond what is held")
        return touched

    def _revived_exits_ended(self, open_orders: list[BrokerOrder], now: datetime) -> None:
        """Default mode, review R2-1 / S1 / N1: watch every exit seen working after its end
        (journal EXIT_SEEN_AFTER_ITS_END) that has not had its end confirmed since.

        A successful sync read shows it ended when its ref is absent from the broker's open
        orders and ``_refresh_orders`` has moved its intent out of WORKING to CANCELLED or
        REJECTED (its own completed-orders row). Such reads are counted by time, never by sync
        calls: a read counts only ``_revived_read_gap()`` seconds or more after the previous
        counted one, so ``exit_no_trace_lookups`` counted reads span at least ``settle_seconds``
        and several syncs inside one ``execute()`` are one read. A read that shows it working (or
        of unknown outcome, refused or halted) and a restart break the run (in memory, like the
        position runs); a failed sync is evidence of neither and leaves it as it is (review C3).
        Its own executions covering it end it at once, whatever state an earlier completed row
        left the intent in (review C2). That evidence alone never brings the stop back (review
        S1: a broker that omits a live order and still lists its old rejection gives the same
        reads): ``_cancel_revived_exits`` then cancels the exit and confirms the cancel, and only
        a confirmed cancel is recorded as its end (``_record_end_again``). An exit whose intent
        is FILLED (its own executions, or its row reports it filled) has ended for good: recorded
        at once, never a stop after it."""
        marks = self._refresh_exit_marks()  # after a start: rebuilds _revived_refs first
        if not self._revived_refs:
            return
        working = {o.order_ref for o in open_orders}
        for ref in [r for r in self._ended_reads if r in working or r not in self._revived_refs]:
            del self._ended_reads[ref]
        shown = {r for r in self._revived_refs if r not in working}
        if not shown:
            return
        gap = self._revived_read_gap()
        for intent in self.store.intents_for(shown):
            ref, m = intent.order_ref, marks[intent.order_ref]
            ended = intent.state in (IntentState.CANCELLED, IntentState.REJECTED)
            filled = self.store.filled_quantity(ref) if ended else 0
            if ended and filled >= intent.quantity > 0:
                # Review C2: its own executions cover it, whatever state its earlier completed
                # row left the intent in: it is FILLED (never a stop after it, never a cancel).
                self.store.set_state(ref, IntentState.FILLED, now, broker_status="Filled")
                self.store.log(now, "INTENT_FILLED", order_ref=ref, idea_id=intent.idea_id,
                               filled=filled, rule="a revived exit's own executions cover it, "
                               "whatever its earlier completed row said")
                intent = self.store.intent(ref)
            if intent.state == IntentState.FILLED:
                self._ended_reads.pop(ref, None)
                self._record_end_again(intent, m, now, evidence="filled",
                                       broker_status=intent.broker_status)
            elif ended:
                run = self._ended_reads.setdefault(ref, [])
                if not run or (now - run[-1]).total_seconds() >= gap:
                    run.append(now)
                if m.cancels:  # review C1: an unconfirmed cancel of a flat idea's exit
                    pos = self.store.position(intent.idea_id)
                    if pos is not None and pos.quantity <= 0:
                        self.store.resolve_exceptions(now, EXIT_CANCEL_UNCONFIRMED,
                                                      idea_id=intent.idea_id, order_ref=ref)
            else:
                self._ended_reads.pop(ref, None)  # unknown outcome, refused or halted

    def _revived_read_gap(self) -> float:
        """Seconds between two counted reads of a revived exit shown ended (at least 1 s)."""
        n = self.config.exit_no_trace_lookups
        return max(self.config.settle_seconds / (n - 1), 1.0)

    def _cancel_revived_exits(self, now: datetime) -> bool:
        """Default mode, review S1: every revived exit shown ended on ``exit_no_trace_lookups``
        counted reads (spread over ``settle_seconds``) is cancelled, and the cancel confirmed
        (``_cancel_confirmed``: applied, or not found, then gone from the working orders and
        listed in the completed orders). In a stale world that changes nothing; in a world where
        the broker hides a live order it really ends it, so no stop is ever placed beside a live
        exit on passive reads. Confirmed: its end is recorded and its stop may come back (in the
        re-read that follows, so a fill that beat the cancel is applied first). Not confirmed:
        EXIT_CANCEL_UNCONFIRMED opens once, nothing is placed for the idea, and the cancel is
        asked again after a new run of reads, at most REVIVED_EXIT_CANCEL_ATTEMPTS times in all
        (journal EXIT_REVIVED_CANCEL_REQUESTED, so the count survives a restart). Returns True
        when a cancel was asked (the caller then re-reads)."""
        if self.config.exit_validity_seconds is not None or not self._ended_reads:
            return False
        due = {r for r, run in self._ended_reads.items()
               if len(run) >= self.config.exit_no_trace_lookups}
        asked = False
        marks = self._refresh_exit_marks()
        for intent in self.store.intents_for(due):
            ref, idea = intent.order_ref, intent.idea_id
            run = self._ended_reads.pop(ref)
            m = marks[ref]
            if m.cancels >= REVIVED_EXIT_CANCEL_ATTEMPTS:
                continue  # the bound: EXIT_CANCEL_UNCONFIRMED stays open and says so
            asked = True
            self.store.log(now, EXIT_REVIVED_CANCEL_REQUESTED, order_ref=ref, idea_id=idea,
                           attempt=m.cancels + 1, reads=[t.isoformat() for t in run],
                           state=intent.state.value,
                           rule="a revived exit shown ended is cancelled and the cancel "
                           "confirmed before its stop may come back")
            if self._cancel_confirmed(ref, idea, "a revived exit shown ended: cancelled to make "
                                      "sure it has ended"):
                self._end_confirmed_by_cancel(intent, m, now)
                continue
            detail = (f"{intent.action.value} {intent.quantity} ({ref}) had been seen working "
                      "after its end and was then shown ended; to make sure it has ended the bot "
                      "asked the broker to cancel it, and the cancel was not confirmed (the "
                      "request failed or was not acknowledged, the order was still listed, or "
                      "the broker could not be read). It may still be working or may have "
                      "filled. Meanwhile its unfilled quantity counts as working: no stop is "
                      "placed or sized up beside it, and a later publisher close that together "
                      "with it could exceed the position is refused (the owner's rule: the "
                      "publisher's exit may be missed rather than open a position on the other "
                      "side). The bot asks again "
                      f"after the broker has again shown it ended on "
                      f"{self.config.exit_no_trace_lookups} reads over "
                      f"{self.config.settle_seconds:g} s, at most {REVIVED_EXIT_CANCEL_ATTEMPTS} "
                      "times in all. Check the order at the broker. Resolves when a cancel is "
                      "confirmed, when the order's own fill is applied, or when the idea is flat "
                      "and the order is not listed working.")
            if self.store.raise_exception(now, EXIT_CANCEL_UNCONFIRMED, detail, idea_id=idea,
                                          order_ref=ref):
                self.store.log(now, EXIT_CANCEL_UNCONFIRMED, order_ref=ref, idea_id=idea)
        return asked

    def _end_confirmed_by_cancel(self, intent: Intent, m: _ExitMarks, now: datetime) -> None:
        """The cancel of a revived exit is confirmed: the intent takes the broker's final state
        (its completed row and every known fill; FILLED if the cancel lost the race), the public
        reason EXIT_CANCELLED_TO_CONFIRM_END, a record for the operator, and its end is recorded."""
        ref, idea = intent.order_ref, intent.idea_id
        try:
            row = next((o for o in self.broker.completed_orders() if o.order_ref == ref), None)
        except BrokerError:
            row = None
        filled = self.store.filled_quantity(ref)
        reported = max(filled, row.filled_quantity if row is not None else 0)
        state = intent.state if row is None else _intent_state(row.status, reported,
                                                                intent.quantity)
        if state not in (IntentState.FILLED, IntentState.CANCELLED, IntentState.REJECTED):
            state = intent.state
        reasons = intent.reasons if EXIT_CANCELLED_TO_CONFIRM_END in intent.reasons \
            else [*intent.reasons, EXIT_CANCELLED_TO_CONFIRM_END]
        self.store.set_state(ref, state, now, broker_status=row.status.value if row is not None
                             else intent.broker_status, reasons=reasons)
        if self.store.resolve_exceptions(now, EXIT_CANCEL_UNCONFIRMED, idea_id=idea,
                                         order_ref=ref):
            self.store.log(now, "EXIT_CANCEL_SETTLED", order_ref=ref, idea_id=idea,
                           state=state.value)
        executed = ("it did not execute" if reported == 0 else
                    f"it executed {reported} of {intent.quantity} before the cancel, and no more")
        if state == IntentState.FILLED:
            executed = f"it had filled ({reported} of {intent.quantity}): no stop follows it"
        detail = (f"{intent.action.value} {intent.quantity} ({ref}) had been seen working after "
                  "its end and was then shown ended on several reads; to make sure it has "
                  "ended the bot asked the broker to cancel it and confirmed that it no longer "
                  f"works (broker: {row.status.value if row is not None else intent.broker_status}"
                  f"): {executed}. If the "
                  "idea still holds a position its stop may now be placed again for what is "
                  "held; if UNPROTECTED_POSITION is open for this idea, no stop works. A later "
                  "publisher close or stop change goes through the normal path. Resolves when "
                  "acknowledged or when the idea is flat.")
        # Journaled always; the record only when a person may want to know before the idea is
        # flat (review C2): not for an exit that filled, nor for an idea already flat.
        self.store.log(now, EXIT_CANCELLED_TO_CONFIRM_END, order_ref=ref, idea_id=idea,
                       state=state.value, filled=reported)
        pos = self.store.position(idea)
        if state != IntentState.FILLED and pos is not None and pos.quantity > 0:
            self.store.raise_exception(now, EXIT_CANCELLED_TO_CONFIRM_END, detail, idea_id=idea,
                                       order_ref=ref)
        self._record_end_again(self.store.intent(ref), m, now, evidence="cancel confirmed",
                               broker_status=row.status.value if row is not None else None)

    def _record_end_again(self, intent: Intent, m: _ExitMarks, now: datetime, *, evidence: str,
                          broker_status: str | None) -> None:
        """A revived exit's end is confirmed (``evidence``: "filled" or "cancel confirmed"):
        its EXIT_SEEN_AFTER_ITS_END record is resolved (review R2-4) and EXIT_ENDED_AGAIN
        journaled (only for these two, review N1). The STOP_RESTORES_AFTER_REVIVAL-th + 1 end
        is the bound: nothing more is placed for this exit and EXIT_SEEN_AFTER_ITS_END opens
        again saying so."""
        ref, idea = intent.order_ref, intent.idea_id
        # Resolved first, then journaled: a crash between the two journals it next sync.
        self.store.resolve_exceptions(now, EXIT_SEEN_AFTER_ITS_END, idea_id=idea, order_ref=ref)
        if intent.state == IntentState.FILLED:
            self.store.resolve_exceptions(now, EXIT_CANCEL_UNCONFIRMED, idea_id=idea,
                                          order_ref=ref)
        self.store.log(now, EXIT_ENDED_AGAIN, order_ref=ref, idea_id=idea,
                       state=intent.state.value, broker_status=broker_status, evidence=evidence,
                       filled=self.store.filled_quantity(ref), times=m.ended_again + 1,
                       rule="a revived exit ends again only on its own fill or a confirmed "
                       "cancel")
        m = self._refresh_exit_marks()[ref]
        pos = self.store.position(idea)
        if m.ended_again > STOP_RESTORES_AFTER_REVIVAL and pos is not None \
                and pos.quantity > 0 and intent.state != IntentState.FILLED:
            why = (f"the broker showed this exit working after it had ended, then ended "
                   f"again, {m.ended_again} times: its stop is not placed again beyond "
                   f"{STOP_RESTORES_AFTER_REVIVAL} times; check the exit order at the "
                   "broker, protect or exit by hand")
            if why not in m.skipped:
                self.store.log(now, "PROTECTIVE_STOP_NOT_REPLACED", order_ref=ref,
                               idea_id=idea, reason=why)
                m.skipped.add(why)
            self.store.raise_exception(now, EXIT_SEEN_AFTER_ITS_END,
                                       self._flips_bound_detail(intent, m),
                                       idea_id=idea, order_ref=ref)

    @staticmethod
    def _flips_bound_detail(intent: Intent, m: _ExitMarks) -> str:
        """The EXIT_SEEN_AFTER_ITS_END text once the bound is reached: true whether the broker
        shows the exit working or ended at any later moment, and whether a stop works or not (it
        is raised once and stays open until the idea is flat)."""
        return (f"{intent.action.value} {intent.quantity} ({intent.order_ref}): the broker has "
                f"shown it working after it had ended, and then ended again, {m.ended_again} "
                f"times. Its stop was placed again at most {STOP_RESTORES_AFTER_REVIVAL} times "
                "after such an end and is not placed again any more; the bot counts the exit as "
                "working whenever the broker shows it working. If UNPROTECTED_POSITION is open "
                "for this idea, no stop works for it. Check the exit order at the broker; protect "
                "or exit by hand. Resolves when the idea is flat.")

    def _surplus_reason(self, intent: Intent, listed: list[BrokerOrder]) -> str | None:
        """Default mode, review S2 / D1: why the orders ``listed`` working under this exit's ref
        would carry it out a second time, or None. Every such order is cancelled
        (``_cancel_surplus_exits``) and an exit in that state is never revived. Orders are
        counted by the broker's own id (review round 2, N4: one order listed twice is one)."""
        distinct = len({o.broker_order_id for o in listed})
        if distinct > 1:
            return (f"{distinct} orders are listed working under this one ref (a second "
                    "submission beside an original the broker had not shown)")
        filled = self.store.filled_quantity(intent.order_ref)
        if intent.state == IntentState.FILLED or filled >= intent.quantity > 0:
            return (f"the exit has already filled ({filled} of {intent.quantity}), by another "
                    "submission under the same ref")
        pos = self.store.position(intent.idea_id)
        if pos is not None and pos.quantity <= 0 and pos.status != "PENDING":
            return "its idea is flat in the ledger"
        return None

    def _cancel_surplus_exits(self, open_orders: list[BrokerOrder], completed: list[BrokerOrder],
                              ours: dict[str, OrderRow], now: datetime,
                              positions: list | None = None) -> bool:
        """Default exit mode, review S2 / D1: an order listed working under an exit's ref while
        its idea is flat, after the exit has filled, beside a second order under that ref, or
        (a resent exit) beyond what the broker holds on corroborated reads is cancelled, every
        listed order under the ref, and the cancel confirmed (each of those orders, by the
        broker's own id, no longer listed and in the completed orders). The operator is told
        once (SURPLUS_EXIT_ORDER); an unconfirmed cancel opens SURPLUS_EXIT_CANCEL_UNCONFIRMED
        (its own kind, review round 2 S1), resolved only by a confirmed cancel or, at a later
        read, once each order it named is unlisted and in the completed orders. At most
        SURPLUS_EXIT_CANCEL_ATTEMPTS cancels per exit; then nothing more is asked or journaled.
        An operator-settled exit is treated the same (its contradiction is also recorded by
        ``_settlement_contradictions``). Returns True when a cancel was asked (the caller
        re-reads). Costs nothing unless an exit's order is listed working or such a cancel is
        outstanding."""
        if self.config.exit_validity_seconds is not None:
            return False
        listed: dict[str, dict[str, BrokerOrder]] = {}
        for o in open_orders:
            row = ours.get(o.order_ref)
            if row is not None and row.role == Role.EXIT and o.remaining > 0:
                # One entry per broker id (review round 2, N4); nothing left: it cannot fill.
                listed.setdefault(o.order_ref, {})[o.broker_order_id] = o
        marks = self._refresh_exit_marks()
        asked = False
        waiting = self._surplus_unconfirmed - set(listed)
        for intent in self.store.intents_for(waiting):
            # An earlier cancel was not confirmed and the ref is unlisted now: resolved once
            # every order then listed is in the completed orders (by the broker's own id).
            ref = intent.order_ref
            ids = set(marks[ref].surplus_ids)
            if not self._orders_ended(ids, open_orders, completed):
                continue
            ended = {o.broker_order_id: o.status.value for o in completed
                     if o.broker_order_id in ids}
            self.store.resolve_exceptions(now, SURPLUS_EXIT_CANCEL_UNCONFIRMED,
                                          idea_id=intent.idea_id, order_ref=ref)
            self.store.log(now, SURPLUS_EXIT_CANCELLED, order_ref=ref, idea_id=intent.idea_id,
                           evidence="no longer listed working; ended at the broker as "
                           + ", ".join(f"#{k} {v}" for k, v in sorted(ended.items())),
                           ended=ended, broker_order_ids=sorted(ids),
                           every_submission=len(ids) >= intent.attempts)
        if not listed:
            return False
        for intent in self.store.intents_for(set(listed)):
            ref, idea = intent.order_ref, intent.idea_id
            orders = list(listed[ref].values())
            if intent.action not in (Action.REDUCE, Action.CLOSE):
                continue
            # An operator-settled exit is not skipped: its order listed beside a flat idea is
            # cancelled like any other (the settlement-contradiction rule records the
            # contradiction as well; cancelling it only removes risk).
            m = marks.setdefault(ref, _ExitMarks(idea))
            why = self._surplus_reason(intent, orders) or self._resend_beyond_held(
                intent, orders, m, positions)
            if why is None:
                continue
            left = sum(o.remaining for o in orders)
            ids = sorted(listed[ref])
            if SURPLUS_EXIT_ORDER not in m.events:
                # Raised first, then journaled (review round 2, N3): a crash between the two
                # raises nothing twice and journals it at the next sighting.
                self.store.raise_exception(
                    now, SURPLUS_EXIT_ORDER,
                    f"{intent.action.value} {intent.quantity} ({ref}): the broker listed "
                    f"{len(orders)} order(s) under this exit's ref working ({left} left) although "
                    f"{why}. Such an order would carry this exit out a second time, beyond what "
                    "it was for: out of what the idea still holds, out of another idea's shares "
                    "in the contract, or as a position on the other side. So the bot cancels "
                    "every order listed under this ref and confirms the cancel (at most "
                    f"{SURPLUS_EXIT_CANCEL_ATTEMPTS} times). While "
                    "SURPLUS_EXIT_CANCEL_UNCONFIRMED is open for this ref the cancel is not "
                    "confirmed: check the broker and cancel it by hand. If LEDGER_REVERSAL is "
                    "open for this idea, it filled first. "
                    + ("" if intent.state == IntentState.FILLED
                       or self.store.filled_quantity(ref) >= intent.quantity else
                       "The exit had not filled: if the idea still holds a position, this exit "
                       "is not carried out for what it holds; exit by hand if it should be. ")
                    + "Acknowledge once read.",
                    idea_id=idea, order_ref=ref)
                self.store.log(now, SURPLUS_EXIT_ORDER, order_ref=ref, idea_id=idea, why=why,
                               listed=len(orders), remaining=left, state=intent.state.value,
                               rule="an exit order that would carry the exit out a second "
                               "time is cancelled")
                m.events.add(SURPLUS_EXIT_ORDER)
            if m.surplus_cancels >= SURPLUS_EXIT_CANCEL_ATTEMPTS:
                detail = (f"{intent.action.value} {intent.quantity} ({ref}): an order under this "
                          f"exit's ref is listed working ({left} left) although {why}, and the bot "
                          f"has already asked {SURPLUS_EXIT_CANCEL_ATTEMPTS} times to cancel such "
                          "orders: it asks no more. Cancel it by hand at the broker. New exposure "
                          "in this instrument is blocked meanwhile. Resolves when the broker no "
                          "longer lists it and shows it in its completed orders.")
                if self.store.raise_exception(now, SURPLUS_EXIT_CANCEL_UNCONFIRMED, detail,
                                              idea_id=idea, order_ref=ref):
                    self.store.log(now, SURPLUS_EXIT_NOT_CANCELLED, order_ref=ref, idea_id=idea,
                                   bound=SURPLUS_EXIT_CANCEL_ATTEMPTS, remaining=left,
                                   broker_order_ids=ids)
                continue
            asked = True
            self.store.log(now, SURPLUS_EXIT_CANCEL_REQUESTED, order_ref=ref, idea_id=idea,
                           attempt=m.surplus_cancels + 1, listed=len(orders), remaining=left,
                           broker_order_ids=ids, rule="cancelled and confirmed: each order "
                           "unlisted and in the completed orders")
            if self._cancel_all_confirmed(ref, idea, set(ids)):
                self.store.resolve_exceptions(self.clock(), SURPLUS_EXIT_CANCEL_UNCONFIRMED,
                                              idea_id=idea, order_ref=ref)
                self.store.log(self.clock(), SURPLUS_EXIT_CANCELLED, order_ref=ref,
                               idea_id=idea, evidence="cancel confirmed", broker_order_ids=ids,
                               every_submission=len(ids) >= intent.attempts)
                if ref in self._revived_refs:  # also the confirmed end review S1 waits for
                    self._ended_reads.pop(ref, None)
                    self._record_end_again(self.store.intent(ref), m, self.clock(),
                                           evidence="cancel confirmed", broker_status=None)
                continue
            detail = (f"{intent.action.value} {intent.quantity} ({ref}): an order under this "
                      f"exit's ref was listed working ({left} left) although {why}; the bot "
                      "asked the broker to cancel it and the cancel was not confirmed (the "
                      "request failed or was not acknowledged, the order was still listed, or the "
                      "broker could not be read). It may still work; if it fills it carries the "
                      "exit out a second time. Check the broker and cancel it by hand. New "
                      "exposure in this instrument is blocked meanwhile, its remaining quantity "
                      "counts as working (the bot's stop does not cover it, and a later close that "
                      "with it could exceed the position is refused). The bot asks again "
                      "whenever it is listed working, at most "
                      f"{SURPLUS_EXIT_CANCEL_ATTEMPTS} times in all. Resolves when a cancel is "
                      "confirmed, or when the broker no longer lists it and shows it in its "
                      "completed orders (not on its absence from the open orders alone).")
            if self.store.raise_exception(self.clock(), SURPLUS_EXIT_CANCEL_UNCONFIRMED, detail,
                                          idea_id=idea, order_ref=ref):
                self.store.log(self.clock(), SURPLUS_EXIT_CANCEL_UNCONFIRMED, order_ref=ref,
                               idea_id=idea)
        return asked

    def _resend_beyond_held(self, intent: Intent, orders: list[BrokerOrder], m: _ExitMarks,
                            positions: list | None) -> str | None:
        """Review S2: an exit sent again after no-trace lookups (journal NO_TRACE_AT_BROKER) whose
        listed working remainder exceeds what the broker holds in the contract on its side: its
        original may have filled without being reported. None when not so, or not corroborated.

        Review round 2, B1 (and the owner's words: "use the existing reconciliation window"): a
        position read alone never decides (the core's rule, review N1). All three must hold:
        (1) this sync's read shows the shortfall; (2) with this read, the same position has been
        read on at least ``exit_no_trace_lookups`` consecutive successful reads spread over at
        least ``settle_seconds`` (the run ``_broker_cover`` keeps per contract, which restarts on
        any other value, on agreement with the ledger, on a failed read and on a restart), so one
        empty or lagging read, or a fill landing between two reads, cannot decide; (3) a fresh
        read of the positions THEN the open orders (in that order: a fill between the two can
        only make the shortfall smaller) shows the same position and the shortfall again. The
        true case (the original filled unreported, the resend resting) therefore waits about
        ``settle_seconds`` (3 reads, 10 s, with the defaults)."""
        if "NO_TRACE_AT_BROKER" not in m.events or positions is None:
            return None
        pos = self.store.position(intent.idea_id)
        if pos is None:
            return None
        key = self._key_of(pos.symbol, pos.asset_class, pos.contract_key)
        sell = all(o.side == OrderSide.SELL for o in orders)

        def shortfall(net: int, listed: list[BrokerOrder]) -> int:
            room = max(net if sell else -net, 0)
            return sum(o.remaining for o in listed) - room

        held = sum(p.quantity for p in positions if p.contract.contract_key == key)
        if shortfall(held, orders) <= 0:
            return None
        window = self._corroborated(self._position_runs.get(key), held)
        if window is None:
            return None  # not corroborated (yet): looked at again at the next syncs
        try:
            again_held = sum(p.quantity for p in self.broker.positions()
                             if p.contract.contract_key == key)
            again = {o.broker_order_id: o for o in self.broker.open_orders()
                     if o.order_ref == intent.order_ref and o.remaining > 0}
        except BrokerError:
            return None  # unreadable: nothing decided now
        if again_held != held or shortfall(again_held, list(again.values())) <= 0:
            return None
        left = sum(o.remaining for o in again.values())
        reads, span = window
        return (f"it was sent again after no-trace lookups and the broker holds "
                f"{max(held if sell else -held, 0)} on its side of the contract (the same on "
                f"{reads} reads over {span:g} s, and again on a fresh read), less than the "
                f"{left} it still has working (its original may have filled without being "
                "reported)")

    def _note_held(self, key: str, net: int, now: datetime) -> None:
        """The owner's settlement rule: every successful read of a contract's position (the
        sync's own read, ``_broker_cover``'s and the settlement check's) joins that contract's
        run of equal reads in ``_held_runs``; any other value restarts it."""
        run = self._held_runs.get(key)
        if run is None or run[-1][1] != net:
            self._held_runs[key] = [(now, net)]
        elif run[-1][0] != now:
            run.append((now, net))

    def _corroborated(self, run: list[tuple[datetime, int]] | None,
                      value: int) -> tuple[int, float] | None:
        """The reconciliation window (review N1's position rule, review round 2): ``value`` read
        now and on the earlier reads of ``run`` (consecutive successful reads of the same value)
        makes at least ``exit_no_trace_lookups`` reads spread over at least ``settle_seconds``.
        Returns (reads, seconds) when it does, else None. Reads at the same time count once."""
        if not run or run[-1][1] != value:
            return None
        now = self.clock()
        times = [t for t, _ in run]
        if times[-1] != now:
            times.append(now)
        # Round 3, N-a: a read counts only when it is spaced from the previous counted one (as
        # the revived-exit reads, ``_revived_read_gap``), so several reads within one sync on a
        # real clock count once.
        gap = self._revived_read_gap()
        counted = [times[0]]
        for t in times[1:]:
            if (t - counted[-1]).total_seconds() >= gap:
                counted.append(t)
        span = (counted[-1] - counted[0]).total_seconds()
        if len(counted) < self.config.exit_no_trace_lookups or span < self.config.settle_seconds:
            return None
        return len(counted), span

    @staticmethod
    def _orders_ended(ids: set[str], open_orders: list[BrokerOrder],
                      completed: list[BrokerOrder]) -> bool:
        """Each of these orders (by the broker's own id) is no longer listed working and is in
        the completed orders."""
        if not ids or any(o.broker_order_id in ids for o in open_orders):
            return False
        return ids <= {o.broker_order_id for o in completed}

    def _cancel_all_confirmed(self, ref: str, idea_id: str, ids: set[str]) -> bool:
        """Cancel every order listed working under ``ref`` (one request per listed order, ``ids``
        their broker ids; a not found ends the run), then confirm by those ids: none listed
        working, each in the completed orders (a terminal row: cancelled, or filled if a cancel
        lost the race)."""
        now = self.clock()
        for _ in range(len(ids)):
            try:
                self.broker.cancel(ref)
            except OrderNotFound:
                break
            except BrokerError as exc:
                self.store.log(now, "CANCEL_FAILED", order_ref=ref, idea_id=idea_id,
                               error=str(exc))
                return False
        for attempt in range(self.config.confirm_attempts):
            if attempt and self.config.confirm_wait_seconds:
                time.sleep(self.config.confirm_wait_seconds)
            try:
                if self._orders_ended(ids, self.broker.open_orders(),
                                      self.broker.completed_orders()):
                    self.store.log(self.clock(), "CANCEL_CONFIRMED", order_ref=ref,
                                   idea_id=idea_id, broker_order_ids=sorted(ids),
                                   reason="a surplus exit order")
                    return True
            except BrokerError:
                continue
        self.store.log(self.clock(), "CANCEL_UNCONFIRMED", order_ref=ref, idea_id=idea_id,
                       broker_order_ids=sorted(ids),
                       reason="a surplus exit order")
        return False

    def _refresh_exit_marks(self) -> dict[str, _ExitMarks]:
        """Bring ``self._exit_marks`` up to the journal: only the rows added since the last call
        (by seq), so a sync costs the same whatever the length of the history."""
        for e in self.store.journal_since(self._exit_marks_seq, _ExitMarks.EVENTS):
            self._exit_marks_seq = e.seq
            if e.order_ref:
                m = self._exit_marks.setdefault(e.order_ref, _ExitMarks(e.idea_id))
                m.add(e)
                if e.event in (EXIT_SEEN_AFTER_ITS_END, EXIT_ENDED_AGAIN):
                    if m.revived > m.ended_again:
                        self._revived_refs.add(e.order_ref)
                    else:
                        self._revived_refs.discard(e.order_ref)
                elif e.event == SURPLUS_EXIT_CANCELLED:
                    self._surplus_unconfirmed.discard(e.order_ref)
                elif e.event in (SURPLUS_EXIT_CANCEL_REQUESTED, SURPLUS_EXIT_NOT_CANCELLED):
                    self._surplus_unconfirmed.add(e.order_ref)
                elif e.event in ("OPERATOR_SETTLEMENT", SETTLED_EXIT_END_PROVEN):
                    # Default mode only: the bounded mode (the paper experiments) keeps main's
                    # rule, the stop of a settled exit placed again on the settlement.
                    if m.settled and not m.proven \
                            and self.config.exit_validity_seconds is None:
                        self._settled_open.add(e.order_ref)
                    else:
                        self._settled_open.discard(e.order_ref)
        return self._exit_marks

    def _mark_stop_cancelled_for_exits(self, idea_id: str, stop: str) -> None:
        """Both exit modes: the idea's stop was cancelled to make room for its live exit(s);
        each of them owes the idea its stop back if it ends without flattening it."""
        live = UNRESOLVED_STATES | {IntentState.WORKING}
        for i in self.store.intents(frozenset(live)):
            if i.idea_id == idea_id and i.action in (Action.REDUCE, Action.CLOSE):
                self.store.log(self.clock(), "EXIT_STOP_CANCELLED", order_ref=i.order_ref,
                               idea_id=idea_id, stop_ref=stop)

    def _restore_stop(self, exit_intent: Intent) -> None:
        """The exit netting cancelled the idea's protective stop to make room for an exit that has
        now ended without flattening the idea (cancelled unfilled or part filled, rejected, or
        refused / failed with nothing sent). Place a stop again, once, for
        what the idea still holds, at the ledger's confirmed stop price, under a new ref
        (``<entry>.STP<n>``) that becomes the idea's stop. Only when every condition holds, from
        broker reads made now: the idea holds a plain execution-series stop and nothing else (no
        target, no backstop; in the default exit mode a target is allowed: the stop alone is
        placed again and PROTECTIVE_TARGET_NOT_REPLACED records the missing target), no other
        exit of the idea may be live, its old stop is gone from the
        working orders and terminal (cancelled) in the completed orders, and the broker's position
        less every working order on the exit side covers it. Written ahead; never resent: a lost
        acknowledgement is adopted by its ref if it appears, a definite failure is not retried.
        ``_maintain_protection`` confirms it in the same sync or reports UNPROTECTED_POSITION."""
        ref, idea = exit_intent.order_ref, exit_intent.idea_id
        pos = self.store.position(idea)
        now = self.clock()
        # The bounded mode (the paper experiments) keeps its rule: only a plain stop and nothing
        # else is placed again. The default mode also gives back the stop of an idea with a target.
        targets_left = self.config.exit_validity_seconds is None

        marks = self._refresh_exit_marks().setdefault(ref, _ExitMarks(idea))

        def skip(why: str) -> None:  # journaled once per reason; checked again next sync
            # Default mode (round 3, N-e): once per reason, whatever numbers its text carries.
            key = why.split(":")[0] if targets_left else why
            if key not in marks.skipped:
                self.store.log(now, "PROTECTIVE_STOP_NOT_REPLACED", order_ref=ref, idea_id=idea,
                               reason=why, **({"key": key} if targets_left else {}))
                marks.skipped.add(key)  # review R2-6: only once the row is written

        if pos is not None and pos.quantity <= 0:
            self.store.resolve_exceptions(now, EXIT_FILLS_NOT_APPLIED, idea_id=idea)
        if pos is None or pos.quantity <= 0 or pos.stop_price is None or not pos.stop_ref:
            return  # flat, or no stop to restore: nothing to protect
        if marks.inferred_absent or marks.pending:
            # Review SHOULD FIX 1: an attempt of this exit had an unknown outcome and was concluded
            # absent from no-trace lookups only (then resent, halted or refused), or ended with no
            # broker evidence at all: it may still be working, or have filled. Never a stop beside
            # it; UNPROTECTED_POSITION stays open (as before this change) for a human.
            return skip("an attempt of this exit had an unknown outcome that only no-trace lookups "
                        "resolved: it may still work at the broker, so no stop is placed beside "
                        "it; check the broker for the exit order, protect or exit by hand")
        if pos.protection_series == "REFERENCE" or pos.backstop_ref \
                or (pos.target_ref and not (targets_left or self.config.restore_stop_beside_target)):
            return skip("only a plain stop is placed again; a target, backstop or reference "
                        "condition is left to a human")
        if ref in self._settled_open:
            return  # settled, its end not proven by the broker yet (_prove_settled_exits)
        if self.store.committed_exit_quantity(idea) > 0 \
                or self._maybe_live_exits(idea_id=idea, exclude={ref}):
            return  # another exit may be live: no stop beside it (checked again next sync)
        old_row = self.store.order(pos.stop_ref)
        contract = _contract_from(pos.contract)
        if old_row is None or contract is None:
            return skip("the idea's stop row or contract is unknown")
        key = self._key_of(pos.symbol, pos.asset_class, pos.contract_key)
        long = pos.position_side == PositionSide.LONG
        side = OrderSide.SELL if long else OrderSide.BUY
        try:
            open_orders = self.broker.open_orders()
            completed = self.broker.completed_orders()
            held = sum(
                p.quantity for p in self.broker.positions() if p.contract.contract_key == key
            )
        except BrokerError as exc:
            self.store.log(now, "PROTECTIVE_STOP_REPLACE_DEFERRED", order_ref=ref, idea_id=idea,
                           error=str(exc))
            return  # unreadable: tried again at the next sync
        self._note_held(key, held, now)
        if any(o.order_ref == pos.stop_ref for o in open_orders):
            return  # the stop still works: _maintain_protection sizes it
        # Review B1 (b): the ledger moves only on executions, an order's status can run ahead of
        # them. While the broker reports any exit of the idea filled beyond what the ledger has
        # applied for it, nothing is placed: the ledger (and the position read) may describe a
        # share that is already gone.
        rows = [*open_orders, *completed]

        def reported(order_ref: str) -> int:
            return max((o.filled_quantity for o in rows if o.order_ref == order_ref), default=0)

        lagging = [
            f"{i.order_ref}: broker {reported(i.order_ref)} > ledger "
            f"{self.store.filled_quantity(i.order_ref)}"
            for i in self.store.intents()
            if i.idea_id == idea and i.action in (Action.REDUCE, Action.CLOSE)
            and reported(i.order_ref) > self.store.filled_quantity(i.order_ref)
        ]
        if lagging:
            if self.store.raise_exception(
                now, EXIT_FILLS_NOT_APPLIED,
                f"the broker reports exit fills the ledger has not applied ({'; '.join(lagging)}); "
                "no protective stop is placed again until the executions catch up",
                idea_id=idea, order_ref=ref,
            ):
                self.store.log(now, EXIT_FILLS_NOT_APPLIED, order_ref=ref, idea_id=idea,
                               lagging=lagging)
            return
        self.store.resolve_exceptions(now, EXIT_FILLS_NOT_APPLIED, idea_id=idea)
        old = [o for o in completed if o.order_ref == pos.stop_ref]
        if not old or any(
            o.status not in (OrderStatus.CANCELLED, OrderStatus.API_CANCELLED) for o in old
        ):
            return skip(f"the old stop {pos.stop_ref} is not confirmed cancelled at the broker")
        groups: dict[str, int] = {}
        for o in open_orders:
            if o.contract.contract_key == key and o.side == side:
                g = o.parent_ref or o.order_ref
                groups[g] = max(groups.get(g, 0), o.remaining)
        room = (held if long else -held) - sum(groups.values())
        # Review B1 (c), (d): the smallest of the ledger after every known fill, the broker
        # position less working exit-side orders, and what the idea held before this exit less
        # what the exit's own status reports filled; nothing when that is zero or less.
        before = pos.quantity + self.store.filled_quantity(ref)
        cover = min(pos.quantity, room, before - reported(ref))
        if cover <= 0:
            return skip(f"nothing to cover: ledger {pos.quantity}, broker room {room}, held "
                        f"before the exit {before} less its reported fill {reported(ref)}")
        n = sum(1 for r in self.store.orders() if r.idea_id == idea and r.role == Role.STOP) + 1
        new_ref = f"{old_row.intent_ref}.STP{n}"
        stop_price = Decimal(pos.stop_price)
        order = OrderIntent(order_ref=new_ref, contract=contract, side=side, quantity=cover,
                            order_type=OrderType.STP, stop_price=stop_price,
                            tif=self.config.protective_tif, reduce_only=True)
        with self.store.tx() as c:
            self.store.insert_order(c, OrderRow(
                order_ref=new_ref, intent_ref=old_row.intent_ref, idea_id=idea, role=Role.STOP,
                parent_ref=None, symbol=contract.symbol, contract_key=contract.contract_key,
                side=side.value, quantity=cover, order_type=OrderType.STP.value,
                stop_price=str(stop_price), status="Recorded", updated_at=now,
            ))
            self.store.set_stop_ref(c, idea, new_ref, now)
            self.store.log(now, "PROTECTIVE_STOP_REPLACE_SUBMIT", order_ref=ref, idea_id=idea,
                           c=c, stop_ref=new_ref, old_stop_ref=pos.stop_ref, quantity=cover,
                           stop_price=str(stop_price),
                           rule="the stop cancelled for an exit that ended unfilled is placed "
                           "again for what is held; once, never resent")
        if pos.target_ref and not any(o.order_ref == pos.target_ref for o in open_orders):
            # Default mode only (the bounded mode skipped above): the target stays out. Worded to
            # be true whatever the stop's own submission does next (review NOTE 4); resolved by
            # _maintain_protection once the idea is flat.
            detail = (f"{ref} ended without flattening the idea; its target {pos.target_ref} at "
                      f"{pos.target_price}, cancelled for that exit, is not placed again (apart "
                      "from the stop, outside their one-cancels-other bracket, the two could sell "
                      f"more than is held). Only the stop is sent again ({new_ref} for {cover}); "
                      "if UNPROTECTED_POSITION is open for this idea, that stop is not working "
                      "either. The target level is not worked and a later target change fails "
                      "(MODIFY_NOT_CONFIRMED). Resolves on its own when the idea is flat.")
            if self.store.raise_exception(now, PROTECTIVE_TARGET_NOT_REPLACED, detail,
                                          idea_id=idea, order_ref=ref):
                self.store.log(now, PROTECTIVE_TARGET_NOT_REPLACED, order_ref=ref, idea_id=idea,
                               target_ref=pos.target_ref, target_price=pos.target_price)
        try:
            acks = self.broker.submit(order, [])
        except AckLost as exc:
            self.store.log(self.clock(), "PROTECTIVE_STOP_REPLACE_ACK_LOST", order_ref=new_ref,
                           idea_id=idea, error=str(exc),
                           rule="never resent: adopted by its ref if it appears at the broker")
            return
        except BrokerError as exc:
            self.store.update_order(new_ref, self.clock(), status="NotSubmitted")
            self.store.log(self.clock(), "PROTECTIVE_STOP_REPLACE_FAILED", order_ref=new_ref,
                           idea_id=idea, error=str(exc), rule="definite failure: not retried")
            return
        for a in acks:
            self.store.update_order(a.order_ref, self.clock(), status=a.status.value,
                                    quantity=a.quantity)
        self.store.log(self.clock(), "PROTECTIVE_STOP_REPLACED", order_ref=ref, idea_id=idea,
                       stop_ref=new_ref, statuses={a.order_ref: a.status.value for a in acks})

    def _prove_settled_exits(self, open_orders: list[BrokerOrder], completed: list[BrokerOrder],
                             positions_read: list, marks: dict[str, _ExitMarks]) -> None:
        """The owner's settlement rule, for EVERY exit settled NOT_AT_BROKER or CANCELLED (round 3,
        review B2: a REDUCE whose netting only resized the stop as much as a CLOSE whose netting
        cancelled it). Until the broker's own records establish its end, the exit counts as
        committed for its last known unfilled quantity (``_maybe_live_exits``): no stop is sized
        up or placed beside it, and STOP_WITHHELD_AFTER_SETTLEMENT leaves those shares to the
        operator and says what is missing now. Once ``_settled_exit_unproven`` finds nothing
        missing (a revived exit also needs its end confirmed by the bot's own cancel, review S1),
        SETTLED_EXIT_END_PROVEN is journaled once: the exit no longer counts, the stop is sized
        (or placed again, for an exit whose netting cancelled it) for the uncovered quantity
        only. Uses only what this sync has read, with per-ref and per-idea lookups (round 3,
        N-d).

        The owner's decision 61, point 3: an exit the owner attested absent at the broker for
        every client (``settlement.release_exit_absent``) needs all of the above except the
        terminal records, and nothing under its ref seen since the attestation; then
        ATTESTED_EXIT_RELEASED is journaled once and it no longer counts (only the bot's own
        protective stop follows, through the normal upkeep). Anything under its ref seen at the
        broker voids the attestation for good (ATTESTATION_VOID) and the rule above applies
        again. A flat idea's settled exit is checked too (proven or released, it stops counting
        for the contract); while it may still work, the idea's OPERATOR_SETTLEMENT_UNVERIFIED
        says so: a fill of it would open the other side."""
        now = self.clock()
        releases = self._release_marks()
        for intent in self.store.intents_for(set(self._settled_open)):
            ref = intent.order_ref
            rel = releases.get(ref, {})
            if "released" in rel:
                self._settled_open.discard(ref)  # released before a restart rebuilt the set
                continue
            if intent.action not in (Action.REDUCE, Action.CLOSE) \
                    or intent.state != IntentState.CANCELLED:
                continue  # an entry, or contradicted (working again: the store counts it)
            pos = self.store.position(intent.idea_id)
            if pos is None:
                continue
            if intent.attempts == 0:
                # Never submitted (rule R's replacement written ahead, then settled before it was
                # sent): the attempt is counted before any request leaves, so no order was ever
                # sent under its ref and nothing of it can execute. Its end needs no broker proof;
                # it stops counting now, before this sync's upkeep could cut the stop for it.
                self.store.log(now, SETTLED_EXIT_END_PROVEN, order_ref=ref,
                               idea_id=intent.idea_id, attempts=0,
                               rule="never submitted: no order was ever sent under its ref, so "
                               "nothing of it can still execute")
                continue
            flat = pos.quantity <= 0
            attested = "attested" in rel and "void" not in rel
            if attested:
                seen = self._seen_under_ref(ref, open_orders, completed)
                if seen or SETTLED_INTENT_CONTRADICTED in intent.reasons:
                    self._void_attestation(intent, seen or ["SETTLED_INTENT_CONTRADICTED"], now)
                    attested = False
            m = marks.get(ref)
            key = self._key_of(pos.symbol, pos.asset_class, pos.contract_key)
            held = sum(p.quantity for p in positions_read if p.contract.contract_key == key)
            if m is not None and m.revived > m.ended_again:
                missing: tuple[str, str] | None = (
                    "revived", ("the order was seen working after its end, and no cancel the bot "
                    "confirmed has ended it since"))
            else:
                if attested or flat:
                    # The window must run for this contract (no stop upkeep reads it for a flat
                    # idea, and the attestation's window starts now).
                    self._note_held(key, held, now)
                missing = self._settled_exit_unproven(
                    intent, open_orders, completed, held, pos, attested=attested,
                    since=rel["attested"].at if attested else None)
            if missing is None and attested:
                self.store.log(now, ATTESTED_EXIT_RELEASED, order_ref=ref,
                               idea_id=intent.idea_id, attempts=intent.attempts,
                               request_id=rel["attested"].detail.get("request_id"),
                               held=pos.quantity, broker=held,
                               rule="attested absent at the broker by the owner; the position is "
                               "confirmed over the window, every working order on the exit side "
                               "is the bot's and nothing under the ref was seen since: it no "
                               "longer counts as committed (never sent again, never replaced)")
                self._settled_open.discard(ref)
                self._release_marks()
                continue
            if missing is None:
                self.store.log(now, SETTLED_EXIT_END_PROVEN, order_ref=ref,
                               idea_id=intent.idea_id, attempts=intent.attempts,
                               rule="the broker's records show the settled exit can no longer "
                               "execute, the position is confirmed and every working order on "
                               "the exit side is the bot's: it no longer counts as committed")
                continue
            if flat:
                self._flat_settled_record(intent, missing, attested)
                continue
            self._withhold_settled_stop(intent, missing, raise_new=missing[0] != "window")

    def _settled_exit_unproven(self, exit_intent: Intent, open_orders: list[BrokerOrder],
                               completed: list[BrokerOrder], held: int,
                               pos: LedgerPosition, *, attested: bool = False,
                               since: datetime | None = None) -> tuple[str, str] | None:
        """The owner's settlement rule (default mode), for an exit an operator settled: what is
        not established yet, as (condition, text), or None when all of it is. (a) The broker's
        own records show the exit can no longer execute: no order under its ref is listed
        working, and a terminal row (cancelled, rejected, inactive or filled) is in the completed
        orders for each of its submissions, counted by broker order id (mere absence from a
        listing proves nothing: another client's order or a late fill cannot be ruled out). (b)
        The remaining position is confirmed: the broker's position in the contract equals the
        ledger's, the same value on the reconciliation window's reads (``_corroborated``); a
        position that agrees but whose window is not complete yet is "window" (waited for
        quietly). (c) Every working order on the exit side of the contract is the bot's own (an
        order that is not, a manual stop or another client's, is one the bot's upkeep cannot size
        its stop around: protection stays with the operator). Per-ref lookups only (N-d).
        ``attested`` (the owner's release, decision 61 point 3): the owner's attestation that the
        order is absent for every client stands in for (a)'s terminal rows, and for nothing
        else; ``since`` (the attestation's time): only the position reads made from then on make
        its window."""
        ref = exit_intent.order_ref
        if any(o.order_ref == ref for o in open_orders):
            return ("listed", f"an order under {ref} is still listed working")
        terminal = {o.broker_order_id for o in completed if o.order_ref == ref
                    and o.status in TERMINAL_STATUSES}
        sent = max(exit_intent.attempts, 1)
        if len(terminal) < sent and not attested:
            return ("terminal", (f"the broker shows a terminal record of {len(terminal)} of the "
                    f"{sent} order(s) sent under {ref}, so another client's order or a late fill "
                    "cannot be ruled out"))
        key = self._key_of(pos.symbol, pos.asset_class, pos.contract_key)
        exit_side = OrderSide.SELL if pos.position_side == PositionSide.LONG else OrderSide.BUY
        foreign = sorted(o.order_ref for o in open_orders if o.contract.contract_key == key
                         and o.side == exit_side and self.store.order(o.order_ref) is None)
        if foreign:
            return ("foreign", (f"orders that are not the bot's work on the exit side of the "
                    f"contract ({', '.join(foreign)}): the bot cannot keep its stop sized around "
                    "them"))
        ledger = sum((1 if p.position_side == PositionSide.LONG else -1) * p.quantity
                     for p in self.store.positions()
                     if p.quantity > 0 and self._key_of(p.symbol, p.asset_class,
                                                         p.contract_key) == key)
        if held != ledger:
            return ("differs", ("the broker's position in the contract differs from the "
                    "ledger's, so the remaining position is not confirmed"))
        run = self._held_runs.get(key)
        if since is not None and run:
            run = [(t, v) for t, v in run if t >= since]
        if self._corroborated(run, held) is None:
            return ("window", (f"the position is being confirmed (the same value on "
                    f"{self.config.exit_no_trace_lookups} spaced reads over "
                    f"{self.config.settle_seconds:g} s)"))
        return None

    def _withhold_settled_stop(self, exit_intent: Intent, missing: tuple[str, str],
                               raise_new: bool = True) -> None:
        """The owner's settlement rule: while a settled exit is not proven ended it counts as
        committed, so the bot's stop does not cover what it may still sell (or buy); this record
        leaves those shares to the operator and says what is missing now. Raised once; its text
        follows the missing condition (rewritten, with one STOP_WITHHELD_REASON row, only when
        it changes: review round 3, N-e). ``raise_new`` False (the window still filling): only
        an open record's text is brought up to date."""
        ref, idea = exit_intent.order_ref, exit_intent.idea_id
        pos = self.store.position(idea)
        if pos is None or pos.quantity <= 0:
            return
        now = self.clock()
        unfilled = max(exit_intent.quantity - self.store.filled_quantity(ref), 0)
        detail = self._withheld_detail(exit_intent, pos, unfilled, missing)
        if raise_new and self.store.raise_exception(
                now, STOP_WITHHELD_AFTER_SETTLEMENT, detail, idea_id=idea, order_ref=ref):
            self.store.log(now, STOP_WITHHELD_AFTER_SETTLEMENT, order_ref=ref, idea_id=idea,
                           missing=missing[0], held=pos.quantity, unfilled=unfilled,
                           rule="a settlement alone never restores protection")
        elif self._withheld_text.get(ref) != detail and self.store.update_exception_detail(
                STOP_WITHHELD_AFTER_SETTLEMENT, detail, idea_id=idea, order_ref=ref):
            self.store.log(now, STOP_WITHHELD_REASON, order_ref=ref, idea_id=idea,
                           missing=missing[0])
        self._withheld_text[ref] = detail

    def _lift_entry_blocks(self, working: set[str]) -> None:
        """An ENTRY_REMAINDER_NOT_CANCELLED record whose order is no longer working is resolved."""
        now = self.clock()
        for e in self.store.exceptions(open_only=True):
            if e.kind == ENTRY_REMAINDER_NOT_CANCELLED and e.order_ref \
                    and e.order_ref not in working:
                self.store.resolve_exceptions(
                    now, ENTRY_REMAINDER_NOT_CANCELLED, idea_id=e.idea_id, order_ref=e.order_ref
                )

    def _stamp_cancelled(self, refs: list[str], reason: str) -> None:
        """Record the public reason on each entry intent the broker now shows cancelled (one that
        lost the race to a fill keeps its own state and reasons)."""
        for ref in refs:
            intent = self.store.intent(ref)
            if intent is not None and intent.state == IntentState.CANCELLED \
                    and reason not in intent.reasons:
                self.store.set_state(ref, intent.state, self.clock(),
                                     reasons=[*intent.reasons, reason])

    def unfilled_entry_refs(self, idea_id: str) -> list[str]:
        """The working entry orders of an idea that holds nothing yet (an OPEN resting unfilled)."""
        pos = self.store.position(idea_id)
        if pos is None or pos.quantity != 0 or pos.status != "PENDING":
            return []
        return [
            i.order_ref for i in self.store.intents(frozenset({IntentState.WORKING}))
            if i.idea_id == idea_id and i.action in (Action.OPEN, Action.ADD)
        ]

    def cancel_unfilled_entry(self, idea_id: str) -> str | None:
        """A publisher follow-up on an idea whose entry is still working and unfilled: cancel that
        entry (confirmed, as above) before anything else. Returns ENTRY_CANCELLED_BEFORE_FILL,
        ENTRY_CANCEL_UNCONFIRMED (the instrument is blocked), or None when there was none. The
        ledger is synced afterwards, so an entry that filled before its cancel shows its fill."""
        refs = self.unfilled_entry_refs(idea_id)
        if not refs:
            return None
        confirmed = [
            ref for ref in refs
            if self._cancel_entry_or_block(
                ref, idea_id, "publisher follow-up before the entry filled",
                ENTRY_CANCELLED_BEFORE_FILL,
                "an unfilled entry never outlives the publisher's own exit",
                f"{ref} is still working after a publisher follow-up on {idea_id} and its cancel "
                "was not confirmed; new exposure in this instrument is blocked",
            )
        ]
        self.sync()
        self._stamp_cancelled(confirmed, ENTRY_CANCELLED_BEFORE_FILL)
        return ENTRY_CANCELLED_BEFORE_FILL if len(confirmed) == len(refs) \
            else ENTRY_CANCEL_UNCONFIRMED

    def flag_exit_while_entry_unknown(self, idea_id: str, action: Action) -> list[str]:
        """A publisher exit on an idea whose entry or add has an unknown acknowledgement (RECORDED
        or UNRESOLVED): open EXIT_WHILE_ENTRY_UNKNOWN for each such order. A flag only: nothing is
        sent, cancelled or resent, and no exposure is blocked by it. Returns the refs flagged."""
        now = self.clock()
        refs = [
            i.order_ref for i in self.store.intents(UNRESOLVED_STATES)
            if i.idea_id == idea_id and i.action in (Action.OPEN, Action.ADD)
        ]
        for ref in refs:
            if self.store.raise_exception(
                now, EXIT_WHILE_ENTRY_UNKNOWN,
                f"a publisher {action.value} arrived while the acknowledgement of {ref} was "
                "unknown; nothing was sent or cancelled for it: if the entry filled, the idea "
                "may still hold a protected position after the publisher's exit",
                idea_id=idea_id, order_ref=ref,
            ):
                self.store.log(now, EXIT_WHILE_ENTRY_UNKNOWN, order_ref=ref, idea_id=idea_id,
                               action=action.value)
        return refs

    def _lift_exit_while_entry_unknown(self, now: datetime) -> None:
        """An EXIT_WHILE_ENTRY_UNKNOWN record closes once no entry or add of its idea is of
        unknown outcome or still working, and the idea holds nothing."""
        flagged = {e.idea_id for e in self.store.exceptions(open_only=True)
                   if e.kind == EXIT_WHILE_ENTRY_UNKNOWN}
        if not flagged:
            return
        live = UNRESOLVED_STATES | {IntentState.WORKING}
        pending = {i.idea_id for i in self.store.intents(frozenset(live))
                   if i.action in (Action.OPEN, Action.ADD)}
        for idea in sorted(flagged - pending):
            pos = self.store.position(idea)
            if pos is None or pos.quantity == 0:
                self.store.resolve_exceptions(now, EXIT_WHILE_ENTRY_UNKNOWN, idea_id=idea)

    def _cancel_entries_for_halt(self, open_orders: list[BrokerOrder]) -> bool:
        """Under the halt no entry or add may keep working (it could fill while nothing else may
        be sent): every working one is cancelled. Returns True when a cancel was requested."""
        entries = {r.order_ref: r for r in self.store.orders() if r.role == Role.ENTRY}
        asked = False
        for o in open_orders:
            row = entries.get(o.order_ref)
            if row is None or o.status == OrderStatus.PENDING_CANCEL:
                continue
            asked |= self._try(
                lambda r=o.order_ref: self.broker.cancel(r),
                "HALT_ENTRY_CANCELLED",
                row.idea_id,
                o.order_ref,
                reason="halt engaged: working entries and adds are cancelled",
                halt_file=str(self.config.halt_file),
            )
        return asked

    # ================================================================== operator settlements

    def settled_without_fill(self) -> list[Intent]:
        """Intents an operator settled as NOT_AT_BROKER or CANCELLED and that no broker evidence
        has contradicted yet."""
        return [
            i for i in self.store.intents(frozenset({IntentState.CANCELLED}))
            if any(r in SETTLED_WITHOUT_FILL_REASONS for r in i.reasons)
            and SETTLED_INTENT_CONTRADICTED not in i.reasons
        ]

    def settlement_record(self, order_ref: str):
        """The journal entry of the operator settlement of ``order_ref`` (None if none)."""
        return next(
            (e for e in reversed(self.store.journal(order_ref))
             if e.event == "OPERATOR_SETTLEMENT"),
            None,
        )

    def settlement_trace(self, intent: Intent, open_orders, fills, completed) -> list[str]:
        """Broker evidence that contradicts a NOT_AT_BROKER or CANCELLED settlement of ``intent``
        (empty: none). NOT_AT_BROKER: any working order, execution or completed order of its refs.
        CANCELLED: the entry working, filled beyond what was applied when it was settled, or a
        bracket child working or filled although nothing had filled; a cancelled, unfilled row is
        the broker confirming the declaration, not a contradiction."""
        record = self.settlement_record(intent.order_ref)
        detail = record.detail if record is not None else {}
        declared = int(
            detail.get("declared_filled", detail.get("before", {}).get("intent", {}).get("filled", 0))
            or 0
        )
        not_at_broker = "OPERATOR_SETTLED_NOT_AT_BROKER" in intent.reasons
        refs = {r.order_ref for r in self.store.orders(intent.order_ref)}
        out = []
        for o in open_orders:
            if o.order_ref in refs and (
                o.order_ref == intent.order_ref or not_at_broker or declared == 0
            ):
                out.append(f"WORKING:{o.order_ref}:{o.status.value}")
        entry_filled = self.store.filled_quantity(intent.order_ref)
        broker_entry = sum(f.quantity for f in fills if f.order_ref == intent.order_ref)
        if max(entry_filled, broker_entry) > declared:
            out.append(f"FILLED:{intent.order_ref}:{max(entry_filled, broker_entry)}>{declared}")
        if not_at_broker or declared == 0:
            child_fills = sorted(
                {f.order_ref for f in fills if f.order_ref in refs and f.order_ref
                 != intent.order_ref}
            )
            out.extend(f"FILLED:{r}" for r in child_fills)
        for o in completed:
            if o.order_ref not in refs:
                continue
            if not_at_broker:
                out.append(f"COMPLETED:{o.order_ref}:{o.status.value}")
            elif o.order_ref == intent.order_ref:
                if o.status == OrderStatus.FILLED or o.filled_quantity > declared:
                    out.append(f"COMPLETED:{o.order_ref}:{o.status.value}:{o.filled_quantity}")
            elif declared == 0 and (o.status == OrderStatus.FILLED or o.filled_quantity > 0):
                # A child of a CANCELLED entry that had filled in part may legitimately fill.
                out.append(f"COMPLETED:{o.order_ref}:{o.status.value}:{o.filled_quantity}")
        return sorted(set(out))

    def _settlement_contradictions(self, open_orders, fills, completed, now) -> set[str]:
        """Review F1: broker evidence for an intent settled as NOT_AT_BROKER or CANCELLED is a
        contradiction, never a normal adoption. The fills were applied as they happened (above);
        the intent takes the broker's state, the verification block is superseded by a blocking
        SETTLED_INTENT_CONTRADICTED and the journal shows the declaration and the evidence.
        Returns the ideas touched."""
        touched: set[str] = set()
        for intent in self.settled_without_fill():
            evidence = self.settlement_trace(intent, open_orders, fills, completed)
            if not evidence:
                continue
            record = self.settlement_record(intent.order_ref)
            detail = record.detail if record is not None else {}
            declared = next(r for r in intent.reasons if r in SETTLED_WITHOUT_FILL_REASONS)
            entry_open = next((o for o in open_orders if o.order_ref == intent.order_ref), None)
            entry_done = next((o for o in completed if o.order_ref == intent.order_ref), None)
            filled = self.store.filled_quantity(intent.order_ref)
            if entry_open is not None:
                state, status = IntentState.WORKING, entry_open.status.value
            elif entry_done is not None:
                state = _intent_state(
                    entry_done.status, max(filled, entry_done.filled_quantity), intent.quantity
                )
                status = entry_done.status.value
            elif filled >= intent.quantity:
                state, status = IntentState.FILLED, OrderStatus.FILLED.value
            else:
                # Only the entry's own evidence decides it: looked up again by recover().
                state, status = IntentState.UNRESOLVED, "Unknown"
            self.store.set_state(
                intent.order_ref, state, now, broker_status=status,
                reasons=[declared, SETTLED_INTENT_CONTRADICTED],
            )
            pos = self.store.position(intent.idea_id)
            if intent.action == Action.OPEN and pos is not None and pos.quantity == 0 \
                    and pos.status == "NOT_FILLED" and state != IntentState.CANCELLED:
                self.store.update_position(intent.idea_id, now, status="PENDING")
            self.store.resolve_exceptions(
                now, OPERATOR_SETTLEMENT_UNVERIFIED, idea_id=intent.idea_id,
                order_ref=intent.order_ref,
            )
            text = (
                f"operator request {detail.get('request_id')} declared {intent.order_ref} "
                f"{declared.removeprefix('OPERATOR_SETTLED_')}; the broker now shows "
                f"{', '.join(evidence)}. Recorded as it happened; new exposure in this contract is "
                "blocked and reconciliation stays unclean until this is cleared after a clean "
                "reconciliation."
            )
            rel = self._release_marks().get(intent.order_ref, {})
            if "attested" in rel and "void" not in rel:
                # The owner's release rested on "absent for every client": it is void for good.
                text += self._void_attestation(intent, evidence, now)
            self.store.raise_exception(
                now, SETTLED_INTENT_CONTRADICTED, text, idea_id=intent.idea_id,
                order_ref=intent.order_ref,
            )
            self.store.log(
                now, SETTLED_INTENT_CONTRADICTED, order_ref=intent.order_ref,
                idea_id=intent.idea_id, declared=declared, request_id=detail.get("request_id"),
                operator=detail.get("operator"), evidence=evidence, filled=filled,
                state=state.value,
                rule="broker evidence contradicts an operator settlement: never adopted silently",
            )
            touched.add(intent.idea_id)
        # The owner's decision 61, point 3: an idea an operator attribution has moved gets its
        # protective upkeep from the next normal cycle like any idea whose fill a sync applied.
        touched |= self._attributed_upkeep(open_orders)
        return touched

    # ------------------------------------------------------------------ operator releases

    def _release_marks(self) -> dict[str, dict]:
        """Per exit ref, its release rows (the owner's decision 61, point 3): ``attested`` (the
        OPERATOR_RELEASE_ATTESTED row), ``released`` (ATTESTED_EXIT_RELEASED), ``void``
        (ATTESTATION_VOID). Read incrementally by seq like the exit marks, so a sync costs the same
        whatever the length of the history; rebuilt from the journal after a start. Kept on the
        instance under its own name, created on first use."""
        state = self.__dict__.get("_release_state")
        if state is None:
            state = self.__dict__["_release_state"] = {"seq": 0, "refs": {}}
        for e in self.store.journal_since(state["seq"], RELEASE_EVENTS):
            state["seq"] = e.seq
            if e.event == OPERATOR_RELEASE_ATTESTED and e.detail.get("status") != "APPLIED":
                continue  # a refused request (journaled under the same name) attests nothing
            if e.order_ref:
                key = {OPERATOR_RELEASE_ATTESTED: "attested", ATTESTED_EXIT_RELEASED: "released",
                       ATTESTATION_VOID: "void"}[e.event]
                state["refs"].setdefault(e.order_ref, {}).setdefault(key, e)
        return state["refs"]

    def release_attestation(self, order_ref: str):
        """The journal row of the owner's attestation that ``order_ref`` is absent (None if none)."""
        return self._release_marks().get(order_ref, {}).get("attested")

    def release_void(self, order_ref: str) -> bool:
        return "void" in self._release_marks().get(order_ref, {})

    def _release_applies(self, intent: Intent | None) -> bool:
        """Whether the release (``settlement.release_exit_absent``) applies to this exit, as far
        as the store can tell (the call also reads the broker): the release's own rule, where an
        exit of unknown outcome not yet held back counts (it is held back within the settle
        period, and the records that name the release stay open past it), and not an exit of
        unknown outcome whose fills the ledger applied (case D: the broker shows its executions,
        so it reached the broker and cannot be attested absent). A record names the release by
        its phrase only where this holds."""
        from tradingbot.execution.settlement import _release_not_applicable

        if intent is None or _release_not_applicable(self, intent) not in (None, "NOT_HELD_BACK"):
            return False
        return not (intent.state in UNRESOLVED_STATES
                    and self.store.filled_quantity(intent.order_ref) > 0)

    def flat_but_exposed(self, idea_id: str) -> None:
        """DECIDED 62, point 3 (default exit mode): a flat idea with an exit of unknown outcome
        after a submission that may still execute keeps that order's own blocking record open,
        with the flat text (``UNKNOWN_OUTCOME_EXIT_NOT_RESENT``: opened now if it was not, as for
        case D, whose record waits for the idea to be flat). Called by the cycle's alert, and at
        once by an attribution that flattened the idea, so the record is open before any later
        step of the same cycle could take new exposure in the contract."""
        if self.config.exit_validity_seconds is not None:
            return
        pos = self.store.position(idea_id)
        if pos is None or pos.quantity > 0:
            return
        for i in self.store.intents(UNRESOLVED_STATES):
            if i.idea_id == idea_id and i.action in (Action.REDUCE, Action.CLOSE) \
                    and i.attempts > 0 and i.quantity > self.store.filled_quantity(i.order_ref):
                self._tell_unknown_exit(i)

    def release_taken_effect(self, order_ref: str) -> bool:
        """ATTESTED_EXIT_RELEASED is journaled for ``order_ref``: the exit no longer counts."""
        return "released" in self._release_marks().get(order_ref, {})

    @staticmethod
    def _seen_under_ref(ref: str, open_orders: list[BrokerOrder],
                        completed: list[BrokerOrder]) -> list[str]:
        """What this sync's reads show under ``ref`` (an attested exit must show nothing)."""
        return sorted({f"WORKING:{o.broker_order_id}" for o in open_orders if o.order_ref == ref}
                      | {f"COMPLETED:{o.broker_order_id}:{o.status.value}" for o in completed
                         if o.order_ref == ref})

    def _void_attestation(self, intent: Intent, seen: list[str], now: datetime) -> str:
        """Anything under an attested exit's ref seen at the broker: the attestation is void for
        good (journaled once); the exit counts again until the broker proves its end. Returns
        the sentence the contradiction record adds."""
        rel = self._release_marks().get(intent.order_ref, {})
        released = "released" in rel
        if "void" not in rel:
            self.store.log(now, ATTESTATION_VOID, order_ref=intent.order_ref,
                           idea_id=intent.idea_id, seen=seen, released=released,
                           request_id=rel["attested"].detail.get("request_id")
                           if "attested" in rel else None,
                           rule="the broker shows the order the owner attested absent: the "
                           "attestation never counts again")
            self._release_marks()
        return (
            f" You had attested {intent.order_ref} absent at the broker for every client "
            f"({release_phrase(intent.order_ref)}); that attestation is void and the order "
            "counts again"
            + (", and the bot's own stop restored on that attestation may now work beside it: if "
               "both execute, the account goes the other way" if released else "")
            + ". Check the account at the broker now.")

    def _withheld_detail(self, exit_intent: Intent, pos: LedgerPosition, unfilled: int,
                         missing: tuple[str, str]) -> str:
        """The STOP_WITHHELD_AFTER_SETTLEMENT text: the settled order's own record (the owner's
        decisions 61 point 3 and 62 point 3). It names what is unresolved (the order, and what
        it may still sell or buy, capped at what is held: "may still be sold by the unresolved
        order"), the held quantity, that those shares are not safe to sell by hand and what a
        hand sale risks, the action that removes the risk (the release by its phrase), and what
        proof is missing. It states no count of shares WITHOUT a working stop of its own: that
        live count is the idea's one alert's (``WITHOUT_STOP_KINDS``, ``_alert_without_stop``),
        so no two open records can state different numbers for the same shares. It depends
        only on the exit, the holding, the attestation and the missing condition, so it is
        rewritten (one STOP_WITHHELD_REASON row) only when one of those changes."""
        ref, idea = exit_intent.order_ref, exit_intent.idea_id
        held = pos.quantity
        may_sell = min(unfilled, held)
        long = pos.position_side == PositionSide.LONG
        side = "short" if long else "long"
        verb, done = ("sell", "sold") if long else ("buy", "bought")
        outcome = next((r.removeprefix("OPERATOR_SETTLED_") for r in exit_intent.reasons
                        if r in SETTLED_WITHOUT_FILL_REASONS), "?")
        attestation = self.release_attestation(ref)
        if attestation is not None and not self.release_void(ref):
            action = (
                f"You attested {ref} absent at the broker for every client (request "
                f"{attestation.detail.get('request_id')}): the bot never sends it again and, once "
                "the rest of the evidence below is in, places only its own stop for the shares "
                "it leaves uncovered. ")
        else:
            action = (
                "To remove that risk: find the order at the broker (all clients) and cancel it if "
                "it works; once you have checked that it is absent for every client, type "
                f"{release_phrase(ref)} (the bot then places only its own stop for the "
                "shares it leaves uncovered, once the position is confirmed; it never sends that "
                "exit again). If you sell by hand anyway, sell no more than the idea's alert "
                f"({HELD_WITHOUT_WORKING_STOP}) says could be sold by hand without an order of the "
                "bot's selling them too, then attribute your executions to the idea "
                f"({attribute_hint(idea)}). ")
        return (
            f"{ref}, settled by you {outcome}, may still {verb} {may_sell} of the {held} "
            f"{pos.symbol} held by {idea} at the broker: the bot counts it as working, so its "
            "stop does not cover those shares (how many of the idea's shares have no working "
            f"stop now is stated by its one alert, {HELD_WITHOUT_WORKING_STOP}). Held: {held}; "
            f"may still be {done} by the unresolved order "
            f"{ref}: {may_sell}. Protection of those "
            "shares is left to you, but they are NOT safe to sell by hand: while that order may "
            "be live, a share you sell by hand can be sold a second time by it, and the account "
            f"would go {side} by up to {may_sell}. " + action
            + "A settlement alone never brings protection back: the bot counts that exit as "
            "working until the broker's own records show it can no longer execute (a terminal "
            "record of each order sent under its ref, none listed working), the position is "
            "confirmed over the reconciliation window, and every working order on the exit side "
            f"is the bot's own. Missing now: {missing[1]}. A stop you place by hand is not the "
            "bot's: the bot then never sizes its own beside it and this record stays open until "
            "the idea is flat. Clears when that evidence is in and the bot's stop covers every "
            "share, or when the idea is flat.")

    def _flat_settled_record(self, exit_intent: Intent, missing: tuple[str, str],
                             attested: bool) -> None:
        """A flat idea whose settled exit may still execute (the owner's decision 62, point 3:
        flat but exposed is visible). After a hand sale and an attribution the ledger is flat, but
        the exit can still fill and open the other side: that order's own blocking record, the
        idea's OPERATOR_SETTLEMENT_UNVERIFIED for it, stays open (``settlement.lift_verified_
        blocks``) and says so with the owner's wording; rewritten (one SETTLED_EXIT_WHILE_FLAT
        row) only when its condition changes."""
        ref, idea = exit_intent.order_ref, exit_intent.idea_id
        pos = self.store.position(idea)
        n = max(exit_intent.quantity - self.store.filled_quantity(ref), 0)
        side = "short" if pos is not None and pos.position_side == PositionSide.LONG else "long"
        attestation = self.release_attestation(ref)
        if attested and attestation is not None:
            what = (f" You attested it absent at the broker for every client (request "
                    f"{attestation.detail.get('request_id')}); this record ends once the broker "
                    "also confirms the position over the window and shows nothing under the ref.")
        else:
            what = ""
        detail = (
            f"The idea {idea} is flat; the order {ref} for {n} may still execute; if it does the "
            f"account is {side} by up to {n} {exit_intent.symbol}; check it at the broker for "
            f"every client, cancel it if found, then {release_phrase(ref)}. New exposure in "
            "this contract stays blocked meanwhile. It also ends if the broker's own records "
            "show the order ended (a terminal record for each order sent under it)." + what
            + f" Missing now: {missing[1]}.")
        if self.store.update_exception_detail(OPERATOR_SETTLEMENT_UNVERIFIED, detail,
                                              idea_id=idea, order_ref=ref):
            self.store.log(self.clock(), SETTLED_EXIT_WHILE_FLAT, order_ref=ref, idea_id=idea,
                           missing=missing[0], attested=attested, unfilled=n,
                           rule="a settled exit of a flat idea may still execute: its block stays")

    def _attributed_upkeep(self, open_orders: list[BrokerOrder]) -> set[str]:
        """The ideas an operator attribution flattened that still have a protective order of
        their own listed working or a record the flat upkeep resolves: the sync visits them
        (``_maintain_protection`` cancels the orders and resolves the records). Ideas still
        holding shares are visited anyway. Costs one catalogue read when nothing was attributed."""
        ideas = self.store.attributed_ideas()
        if not ideas:
            return set()
        listed = {o.order_ref for o in open_orders}
        recorded = {e.idea_id for e in self.store.exceptions(open_only=True)
                    if e.kind in FLAT_RESOLVED_KINDS}
        out = set()
        for idea in sorted(ideas):
            pos = self.store.position(idea)
            if pos is None or pos.quantity > 0 or pos.status == "PENDING":
                continue
            refs = {pos.stop_ref, pos.target_ref, pos.backstop_ref} - {None}
            if refs & listed or idea in recorded:
                out.add(idea)
        return out

    def _check_order_fills(self, now: datetime) -> None:
        """Correction 1 (the review's startup invariant): for every order row, the fills the
        store holds for it sum to its ``filled_quantity`` (``apply_fill``,
        ``set_declared_remainder`` and an earlier version's re-base keep the two equal). A row
        where they differ (a store changed outside the bot, or damaged) opens a blocking
        ORDER_FILLS_DISAGREE naming the order and both numbers (CLEAR-class; raised again at the
        next start while they differ). Once per process, at its first sync."""
        self._fills_checked = True
        for ref, idea, filled, rows in self.store.order_fill_mismatches():
            detail = (f"{ref} ({idea}): its order row says {filled} filled, but the fills the "
                      f"store holds for it sum to {rows}. Every change of the ledger keeps the "
                      "two equal, so the store was changed outside the bot or damaged. New "
                      "exposure in this contract is blocked. Compare the idea's ledger with the "
                      "broker's executions of the order and its position, then clear this once "
                      "reconciliation is clean (it opens again at the next start while the two "
                      "differ).")
            if self.store.raise_exception(now, ORDER_FILLS_DISAGREE, detail, idea_id=idea,
                                          order_ref=ref):
                self.store.log(now, ORDER_FILLS_DISAGREE, order_ref=ref, idea_id=idea,
                               filled_quantity=filled, fills_sum=rows)

    def _earlier_declarations(self, fills, open_orders, positions_read, now) -> set[str]:
        """Correction 1, item 4: every FILLED declaration an earlier version recorded (no
        ``declared_rule`` mark) and did not finish is identified by a blocking
        DECLARED_FILL_FROM_EARLIER_VERSION naming the row, from the first sync after the upgrade.
        That version kept the declared PART as ``declared_quantity`` and applied the broker's
        executions on top, so its row cannot be read with this version's rule: its quantities are
        left alone (the evidence pass and ``apply_fill`` pass it by) and the broker's executions
        of its order are held, not applied, while it is open (the record says how many). The
        record's text follows the condition (journaled once per change) and names any protective
        order of the idea working for more than the broker holds. It resolves once the operator
        has re-based the row with the order's total (``settlement._correct_declaration``), which
        is accepted only if the broker's position then agrees (EARLIER_DECLARATION_REBASED).
        Returns the order refs held."""
        rows = self.store.earlier_declared_fills()
        held_refs = {d["order_ref"] for d in rows}
        for kind, idea, ref in self.store.open_exception_refs(
                (DECLARED_FILL_FROM_EARLIER_VERSION,)):
            if ref not in held_refs and self.store.resolve_exceptions(
                    now, DECLARED_FILL_FROM_EARLIER_VERSION, idea_id=idea, order_ref=ref):
                self.store.log(now, EARLIER_DECLARATION_REBASED, order_ref=ref, idea_id=idea,
                               rule="the operator's total re-based the earlier version's "
                               "declaration under this version's rule")
        for d in rows:
            ref, idea = d["order_ref"], d["idea_id"]
            waiting = sorted(f.exec_id for f in fills
                             if f.order_ref == ref and not self.store.has_fill(f.exec_id))
            pos = self.store.position(idea)
            held = None
            if pos is not None:
                key = self._key_of(pos.symbol, pos.asset_class, pos.contract_key)
                held = sum(p.quantity for p in positions_read if p.contract.contract_key == key)
            detail = (
                f"{d['exec_id']}: a FILLED declaration for {ref} ({idea}) that an earlier version "
                f"of the bot recorded and did not finish ({d['declared_state']}: "
                f"{d['quantity']} still counted, declared {d['declared_quantity']}). That version "
                "kept the declared part, not the order's total, and applied the broker's "
                "executions on top, so this version leaves the row's quantities as they are and "
                f"applies none of the broker's executions of {ref} while this record is open "
                f"({len(waiting)} reported and waiting"
                + (f": {', '.join(waiting)}" if waiting else "") + "). New exposure in this "
                f"contract is blocked. Compare the idea's ledger ({pos.quantity if pos else '?'}) "
                f"with the broker's position in the contract ({held}) and with every execution of "
                f"{ref} at the broker (all clients). Then either settle the order's total "
                f"({settle_phrase(ref, 'FILLED', '<total>', '<price>')}), accepted only if the "
                "ledger, with every execution of the order applied, then agrees with the broker's "
                "position; or, once the contract reconciles clean as it stands (these executions "
                "aside), clear this record: the ledger is kept and the held executions replace "
                "the declaration. If neither is possible, the earlier version left the ledger "
                "wrong: trade the difference at the broker by hand first.")
            beyond = self._protective_beyond(pos, open_orders, held) \
                if pos is not None and held is not None else []
            if beyond:
                detail += (f" The bot's {', '.join(beyond)} work(s) for more than the broker's "
                           "position: left working, with UNPROTECTED_POSITION open (a position "
                           "read alone never lowers protection), until the lower position is "
                           "confirmed over the reconciliation window; then resized to it, or "
                           "cancelled when nothing is left to cover.")
            with self.store.tx() as c:  # the record and its journal row together (correction 2)
                if self.store.raise_exception(now, DECLARED_FILL_FROM_EARLIER_VERSION, detail,
                                              idea_id=idea, order_ref=ref, c=c):
                    event = DECLARED_FILL_FROM_EARLIER_VERSION
                elif self.store.update_exception_detail(DECLARED_FILL_FROM_EARLIER_VERSION,
                                                        detail, idea_id=idea, order_ref=ref, c=c):
                    event = f"{DECLARED_FILL_FROM_EARLIER_VERSION}_CHANGED"
                else:
                    continue
                self.store.log(now, event, order_ref=ref, idea_id=idea, c=c, exec_id=d["exec_id"],
                               state=d["declared_state"], still_counted=d["quantity"],
                               declared=d["declared_quantity"], waiting=waiting,
                               broker_held=held, protective=beyond,
                               rule="an earlier version's unfinished declaration is never "
                               "processed silently: its quantities are left alone until the "
                               "operator re-bases it")
        return held_refs

    def _declared_fill_evidence(self, completed, now, open_orders=(),
                                positions_read=None) -> set[str]:
        """Review F10: broker executions for an intent an operator settled FILLED replace the
        declaration, never add to it. While they cover only part of it and the order is not over,
        the declared remainder still counts (the ledger holds the larger of declared and
        evidenced) and the contract stays blocked. Once they cover it, or the entry's completed row
        shows the order over, the ledger holds exactly the broker's fills; a quantity or average
        price that differs from the declaration opens SETTLEMENT_DIFFERS_FROM_BROKER (blocking
        only for a quantity), otherwise the verification block closes on that evidence. Returns
        the ideas touched.

        Each broker execution already replaced the declared quantity it covers when it was
        applied (``ExecutionStore.apply_fill``), so the remainder set here equals what still
        counts and moves nothing; dropping what is left once the order is over moves the
        position with the order's own sign. ``declared_quantity`` is the operator's total for
        the order, so executions reported before the declaration count towards it and never
        replace it.

        An EXIT's remainder is given back (its shares counted again) only through the gate
        (``_give_back_gate``; the lead's decision on the review of e26e2c6, item 2): when the
        broker's position in the contract, confirmed over the reconciliation window, holds the
        shares the ledger would then hold, every other order of unknown outcome counted as not
        filled (correction 2). When it agrees with the declaration the remainder stays counted
        for good (KEPT; SETTLEMENT_DIFFERS_FROM_BROKER says so and blocks); when it is
        unconfirmed, agrees with neither, cannot tell them apart, or holds the shares only if
        another order of unknown outcome filled, the remainder stays counted,
        OPERATOR_SETTLEMENT_UNVERIFIED says why and blocks, and the next sync looks again. A
        give-back therefore never takes the contract's ledger above the broker's confirmed
        position, and no stop is sized from it for a share the confirmed position does not
        hold. What the gate cannot see: reads that agree while all are stale, and a difference
        elsewhere in the contract that the same numbers fit; kept below the broker, the ledger
        may leave a share there without a stop (the record says so). An ENTRY's
        remainder still goes at once: the ledger then holds less than the broker, never more, so
        the bot's own orders can never sell more than is held. Each row's writes, its record and
        its journal rows are one transaction: a crash leaves the row as it was, and the next sync
        does it again (before, a crash after REPLACED lost QUANTITY_DIFFERS for good)."""
        touched: set[str] = set()
        done = {o.order_ref for o in completed}
        for d in self.store.declared_fills(DECLARED_COUNTING_STATES):
            if d["declared_rule"] is None:
                continue  # an earlier version's row: never processed (_earlier_declarations)
            ref = d["order_ref"]
            evidence = self.store.evidenced_fills(ref)
            got = sum(f["quantity"] for f in evidence)
            if got == 0:
                continue
            declared, price = int(d["declared_quantity"]), Decimal(d["price"])
            intent = self.store.intent(ref)
            idea = d["idea_id"]
            exec_ids = [f["exec_id"] for f in evidence]
            avg = sum(Decimal(f["price"]) * f["quantity"] for f in evidence) / got
            gate = None
            if got < declared:
                if d["declared_state"] == "KEPT":
                    continue  # decided: it waits for the executions, a correction or a clear
                if ref not in done:
                    remainder = declared - got
                    if d["declared_state"] != "PARTIAL" or d["quantity"] != remainder:
                        with self.store.tx() as c:
                            self.store.set_declared_remainder(d["exec_id"], remainder, "PARTIAL",
                                                              now, c=c)
                            self.store.raise_exception(
                                now, OPERATOR_SETTLEMENT_UNVERIFIED,
                                f"the broker shows {got} of the {declared} declared for {ref}; "
                                f"the remaining {remainder} stays counted and the contract "
                                "blocked until it is evidenced or the settlement corrected",
                                idea_id=idea, order_ref=ref, c=c,
                            )
                            self.store.log(
                                now, "DECLARED_FILL_PARTIAL", order_ref=ref, idea_id=idea, c=c,
                                declared=declared, evidenced=got, still_counted=remainder,
                                exec_ids=exec_ids,
                                rule="evidenced part replaces the declaration; the rest stays "
                                "counted",
                            )
                        touched.add(idea)
                    continue
                if d["role"] != Role.ENTRY.value and d["quantity"] > 0:
                    gate = self._give_back_gate(d, open_orders, positions_read, now)
                    if gate["verdict"] != GIVE_BACK:
                        if self._keep_declared(d, got, avg, exec_ids, gate, now):
                            touched.add(idea)
                        continue
            with self.store.tx() as c:
                self.store.set_declared_remainder(d["exec_id"], 0, "REPLACED", now, c=c)
                self.store.log(
                    now, "DECLARED_FILL_REPLACED", order_ref=ref, idea_id=idea, c=c,
                    declared=declared, declared_price=str(price), broker_quantity=got,
                    broker_avg_price=str(avg.quantize(Decimal("0.0001"))), exec_ids=exec_ids,
                    rule="the broker's executions replace the operator's declaration",
                    **({"given_back": d["quantity"], "broker_held": gate["held"]} if gate else {}),
                )
                if self.store.resolve_exceptions(now, OPERATOR_SETTLEMENT_UNVERIFIED,
                                                 idea_id=idea, order_ref=ref, c=c):
                    self.store.log(now, "OPERATOR_SETTLEMENT_VERIFIED", order_ref=ref,
                                   idea_id=idea, c=c,
                                   rule="the broker's own executions for the settled intent")
                if d["declared_state"] == "KEPT":
                    # The executions the broker had not shown have come: the record that kept
                    # the declaration describes a difference that is gone.
                    self.store.resolve_exceptions(now, SETTLEMENT_DIFFERS_FROM_BROKER,
                                                  idea_id=idea, order_ref=ref, c=c)
                if got != declared or avg != price:
                    what = QUANTITY_DIFFERS if got != declared else "PRICE_DIFFERS"
                    detail = (
                        f"{what}: operator declared {declared} @ {price} for {ref}; the broker's "
                        f"executions show {got} @ {avg.quantize(Decimal('0.0001'))}. The ledger "
                        "now holds the broker's fills" + (
                            "; new exposure in this contract is blocked until cleared"
                            if got != declared else ""))
                    if gate is not None:
                        detail += (
                            f". The order is over and the broker's position in the contract "
                            f"({gate['held']}, the same on {gate['window'][0]} reads over "
                            f"{gate['window'][1]:g} s) holds the {d['quantity']} declared and "
                            "not executed: they count again. That position is the whole "
                            "contract's: what it holds may be them, or another difference in "
                            "the contract (another idea's, or a trade not attributed)")
                    self.store.raise_exception(now, SETTLEMENT_DIFFERS_FROM_BROKER, detail,
                                               idea_id=idea, order_ref=ref, c=c)
                if intent is not None and got < intent.quantity \
                        and intent.state == IntentState.FILLED:
                    self.store.set_state(ref, IntentState.CANCELLED, now, c=c)
            touched.add(idea)
        return touched

    def _give_back_gate(self, d: dict, open_orders, positions_read, now: datetime) -> dict:
        """The gate on an exit's declared remainder ``d['quantity']`` once its order is over with
        fewer executions than declared. The broker's position in the idea's contract (this sync's
        read, every idea in the contract counted) is compared with the ledger's net position with
        the remainder counted and with it given back, allowing, as the settlement's own check
        does (``settlement._position_contradiction``), for the other intents of unknown outcome
        in the contract. The position must be confirmed over the reconciliation window
        (``_corroborated``: the same value on ``exit_no_trace_lookups`` spaced reads over
        ``settle_seconds``; a restart, a failed read or another value starts it again).
        Correction 2 (the review of 602dfc3): when shares come back, such an order that would
        explain a position short of the given-back ledger counts only as possibly filled, never
        as filled: GIVE_BACK needs the confirmed position to hold the given-back ledger without
        it (a long idea: ``held - given_back >= 0``; a short one: ``<= 0``), otherwise AMBIGUOUS.
        Returns the verdict and its numbers."""
        pos = self.store.position(d["idea_id"])
        key = self._key_of(pos.symbol, pos.asset_class, pos.contract_key)
        long = pos.position_side == PositionSide.LONG
        with_declaration = self._ledger_net(key)
        given_back = with_declaration + (1 if long else -1) * d["quantity"]
        out = {"key": key, "held": None, "window": None, "with_declaration": with_declaration,
               "given_back": given_back, "band": (0, 0), "protective": []}
        if positions_read is None:
            return {**out, "verdict": UNCONFIRMED}
        held = sum(p.quantity for p in positions_read if p.contract.contract_key == key)
        self._note_held(key, held, now)  # the window runs for this contract from now on
        lo, hi = self._unknown_outcome_band(key, d["order_ref"])
        window = self._corroborated(self._held_runs.get(key), held)
        out.update(held=held, window=window, band=(lo, hi),
                   protective=self._protective_beyond(pos, open_orders, held))
        fits_given, fits_kept = (lo <= held - x <= hi for x in (given_back, with_declaration))
        holds_given = (held - given_back) * (1 if long else -1) >= 0  # the band never decides
        if window is None:
            verdict = UNCONFIRMED
        elif fits_given and holds_given and not fits_kept:
            verdict = GIVE_BACK
        elif fits_kept and not fits_given:
            verdict = DECLARATION
        else:
            verdict = AMBIGUOUS if fits_given else NEITHER
        return {**out, "verdict": verdict, "fits_kept": fits_kept}

    def _unknown_outcome_band(self, key: str, exclude_ref: str) -> tuple[int, int]:
        """How far the other intents of unknown outcome in the contract could still move the
        broker's position from the ledger's, as (lowest, highest) signed quantity: the band the
        settlement allows for (``settlement._position_contradiction``)."""
        lo = hi = 0
        for other in self.store.intents(UNRESOLVED_STATES):
            if other.order_ref == exclude_ref or other.action == Action.MODIFY:
                continue
            p = self.store.position(other.idea_id)
            okey = other.contract_key or (self._key_of(p.symbol, p.asset_class, p.contract_key)
                                          if p is not None else f"SYMBOL:{other.symbol}")
            if okey != key:
                continue
            left = max(other.quantity - self.store.filled_quantity(other.order_ref), 0)
            signed = (1 if other.side == OrderSide.BUY.value else -1) * left
            lo, hi = lo + min(0, signed), hi + max(0, signed)
        return lo, hi

    @staticmethod
    def _protective_beyond(pos: LedgerPosition, open_orders, held: int) -> list[str]:
        """The idea's own protective orders listed working for more than the broker's position
        on the idea's side (``held``, the contract's signed position), as ``<role> <ref> for
        <quantity>``."""
        long = pos.position_side == PositionSide.LONG
        side = OrderSide.SELL if long else OrderSide.BUY
        room = max(held if long else -held, 0)
        listed = {o.order_ref: o for o in open_orders}
        out = []
        for role, ref in (("stop", pos.stop_ref), ("target", pos.target_ref),
                          ("backstop", pos.backstop_ref)):
            o = listed.get(ref) if ref else None
            if o is not None and o.working and o.side == side and o.remaining > room:
                out.append(f"{role} {ref} for {o.remaining}")
        return out

    def _keep_declared(self, d: dict, got: int, avg: Decimal, exec_ids: list[str], gate: dict,
                       now: datetime) -> bool:
        """The gate did not give an exit's declared remainder back: it stays counted. KEPT (the
        confirmed position agrees with the declaration): SETTLEMENT_DIFFERS_FROM_BROKER, blocking,
        says that the operator declared N, the broker's executions show M and the order over, and
        the broker's position agrees with the declaration; the verification block closes on that
        evidence; decided once. Otherwise (held): the row stays PARTIAL and
        OPERATOR_SETTLEMENT_UNVERIFIED, blocking, says why and names any protective order of the
        idea working for more than the broker holds, and, when the ledger is kept below the
        broker's position, that a share beyond it may be without a stop; its text follows the
        condition (journaled once per change). One transaction. Returns True when something was
        written."""
        ref, idea = d["order_ref"], d["idea_id"]
        declared, price, q = int(d["declared_quantity"]), Decimal(d["price"]), d["quantity"]
        held, kept, given = gate["held"], gate["with_declaration"], gate["given_back"]
        facts = {"declared": declared, "evidenced": got, "still_counted": q,
                 "exec_ids": exec_ids, "broker_held": held, "ledger_with_declaration": kept,
                 "ledger_given_back": given}
        if gate["verdict"] == DECLARATION:
            reads, span = gate["window"]
            detail = (
                f"{QUANTITY_DIFFERS}: operator declared {declared} @ {price} for {ref}; the "
                f"broker's executions show {got} @ {avg.quantize(Decimal('0.0001'))} and the "
                f"order over; the broker's position in the contract ({held}, the same on {reads} "
                f"reads over {span:g} s) agrees with the declaration, so the {q} declared and not "
                "executed stay counted: the ledger holds the declaration, not the executions. New "
                "exposure in this contract is blocked until cleared")
            with self.store.tx() as c:
                self.store.set_declared_remainder(d["exec_id"], q, "KEPT", now, c=c)
                self.store.log(now, DECLARED_FILL_KEPT, order_ref=ref, idea_id=idea, c=c,
                               **facts, reads=reads, seconds=span,
                               rule="the order is over with fewer executions than declared and "
                               "the broker's confirmed position agrees with the declaration: "
                               "the declared rest stays counted")
                if self.store.resolve_exceptions(now, OPERATOR_SETTLEMENT_UNVERIFIED,
                                                 idea_id=idea, order_ref=ref, c=c):
                    self.store.log(now, "OPERATOR_SETTLEMENT_VERIFIED", order_ref=ref,
                                   idea_id=idea, c=c,
                                   rule="the broker's confirmed position agrees with the "
                                   "declaration")
                self.store.raise_exception(now, SETTLEMENT_DIFFERS_FROM_BROKER, detail,
                                           idea_id=idea, order_ref=ref, c=c)
            return True
        lead = (f"{ref}: the operator declared {declared}; the broker's executions show {got} and "
                f"the order over. The {q} declared and not executed stay counted and new "
                "exposure in this contract is blocked: an exit's declared shares come back to the "
                "ledger only when the broker's confirmed position holds them. ")
        if held is None:
            why = "The broker's position was not read."
        elif gate["verdict"] == UNCONFIRMED:
            why = (f"The broker's position in the contract ({held}) is being confirmed over the "
                   f"reconciliation window: the shares come back if it holds {given}, they stay "
                   f"counted if it holds {kept}.")
        else:
            lo, hi = gate["band"]
            if gate["verdict"] == NEITHER:
                how = (f"agrees neither with the ledger with the declaration ({kept}) nor with "
                       f"the shares given back ({given})")
            elif gate["fits_kept"]:
                how = (f"cannot tell the ledger with the declaration ({kept}) from the shares "
                       f"given back ({given}) while other orders of unknown outcome in the "
                       f"contract may still move it ({lo:+d} to {hi:+d})")
            else:  # correction 2: such an order counts only as possibly filled
                how = (f"would hold the shares given back ({given}) only if another order of "
                       "unknown outcome in the contract has filled, and such orders may still "
                       f"move it ({lo:+d} to {hi:+d}): shares come back only when the position "
                       "holds them with every such order counted as not filled")
            why = (f"The broker's position in the contract ({held}, confirmed over the "
                   f"reconciliation window) {how}: check the position and every execution of "
                   f"{ref} at the broker (all clients), then correct the settlement "
                   f"({settle_phrase(ref, 'FILLED', '<total>', '<price>')}) or fix the account.")
        if held is not None and (held - kept) * (given - kept) > 0:  # beyond it, the idea's side
            why += (" The ledger is kept below the broker's position: a share the broker holds "
                    "beyond it may be without a stop of the bot's.")
        if gate["protective"]:
            why += (f" The bot's {', '.join(gate['protective'])} work(s) for more than the "
                    "broker's position: left working, with UNPROTECTED_POSITION open (a position "
                    "read alone never lowers protection), until the lower position is confirmed "
                    "over the reconciliation window; then resized to it, or cancelled when "
                    "nothing is left to cover.")
        detail = lead + why
        with self.store.tx() as c:
            if d["declared_state"] != "PARTIAL":
                self.store.set_declared_remainder(d["exec_id"], q, "PARTIAL", now, c=c)
            changed = self.store.raise_exception(
                now, OPERATOR_SETTLEMENT_UNVERIFIED, detail, idea_id=idea, order_ref=ref, c=c,
            ) or self.store.update_exception_detail(OPERATOR_SETTLEMENT_UNVERIFIED, detail,
                                                    idea_id=idea, order_ref=ref, c=c)
            if changed:
                self.store.log(now, DECLARED_FILL_HELD, order_ref=ref, idea_id=idea, c=c,
                               **facts, verdict=gate["verdict"], protective=gate["protective"],
                               rule="an exit's declared shares come back only when the broker's "
                               "confirmed position holds them")
        return changed or d["declared_state"] != "PARTIAL"

    def _broker_state_unknown(self) -> bool:
        return any(
            e.kind in ACCOUNT_BLOCKING_KINDS for e in self.store.exceptions(open_only=True)
        )

    def mark_broker_unreadable(self, read: str, exc: BaseException) -> None:
        """A caller (the runtime service's broker probe) saw the broker unreadable: protection
        becomes UNKNOWN and new exposure is blocked until a full sync succeeds, exactly as when a
        read of the coordinator's own fails (review F1)."""
        self._broker_unreadable(read, exc)

    def _broker_unreadable(self, read: str, exc: BaseException) -> None:
        """A broker read failed: every open position's protection becomes UNKNOWN and an open
        BROKER_STATE_UNKNOWN exception blocks new exposure until a full sync succeeds (F1)."""
        now = self.clock()
        self.store.log(now, "SYNC_FAILED", read=read, error=str(exc))
        self._position_runs.clear()  # a failed read is never a quantity: corroboration restarts
        self._held_runs.clear()
        self._stop_cover.clear()  # rule R: no stop cover is known until a check succeeds again
        self._protective_cover.clear()
        for p in self.store.positions():
            if p.quantity > 0 and p.stop_price is not None and p.protection != "UNKNOWN":
                self.store.update_position(p.idea_id, now, protection="UNKNOWN")
        detail = (
            f"broker {read} read failed: {exc}; protection unknown and new exposure blocked "
            "until a full broker sync succeeds"
        )
        if self.store.raise_exception(now, BROKER_STATE_UNKNOWN, detail):
            self.store.log(now, BROKER_STATE_UNKNOWN, read=read, error=str(exc))

    # ================================================================== actions

    def _open(self, source, action, gate, ref, account, now) -> ExecutionOutcome:
        assert action.instrument is not None and action.position_side is not None
        idea_id = f"{source.source_id}:{action.action_id}"
        if self.store.position(idea_id) is not None:
            return self._refuse(source, action, gate, ref, account, ["IDEA_ALREADY_EXISTS"], now)
        if self.opposite_idea(action.instrument, action.position_side):
            return self._refuse(
                source, action, gate, ref, account, [OPPOSITE_IDEA_IN_SAME_CONTRACT], now
            )
        contract, problem = self._resolve_contract(action.instrument)
        if problem:
            return self._refuse(source, action, gate, ref, account, [problem], now)
        plan = gate.plan
        problem = self._plan_problem(plan, contract)
        if problem:
            return self._refuse(source, action, gate, ref, account, [problem], now)
        long = action.position_side == PositionSide.LONG
        side = OrderSide.BUY if long else OrderSide.SELL
        qty = fill_quantity(
            Action.OPEN, self.policy, None, per_signal=plan.quantity if plan else None
        )
        if plan is None:
            stop, target = _dec(action.stop_price), _dec(action.target_price)
            entry_level = action.entry_reference
        else:  # the gateway's prices, each in its own series
            stop, target = plan.stop, plan.target
            entry_level = str(plan.execution_reference)
        reference_series = plan is not None and plan.protection_series == "REFERENCE"
        rules = _rule_problems(
            contract,
            qty,
            stop=None if reference_series else stop,
            target=None if reference_series else target,
            backstop=plan.backstop_stop if plan else None,
        )
        if rules:
            return self._refuse(source, action, gate, ref, account, rules, now)
        limit, reasons = self._entry_checks(contract, side, qty, entry_level, idea_id, now,
                                            fixed_limit=_anchored_limit(plan),
                                            anchor_quote_age=_anchor_quote_age(plan),
                                            anchor_stop=_held_stop(plan, plan.stop if plan
                                                                   else None),
                                            anchor_stop_distance=_stop_spec(plan),
                                            risk_stop=stop, risk_plan=plan,
                                            risk_backstop=plan.backstop_stop if plan else None,
                                            action=Action.OPEN)
        if reasons:
            return self._refuse(source, action, gate, ref, account, reasons, now, idea_id=idea_id)
        exit_side = OrderSide.SELL if long else OrderSide.BUY
        entry = OrderIntent(
            order_ref=ref,
            contract=contract,
            side=side,
            quantity=qty,
            order_type=OrderType.LMT,
            limit_price=limit,
            tif=TimeInForce.DAY,
        )
        children = []
        if reference_series:
            children = self._reference_children(ref, contract, exit_side, qty, plan, long)
            if not supports_price_conditions(self.broker):
                return self._refuse(
                    source, action, gate, ref, account, [CONDITIONS_UNSUPPORTED], now,
                    idea_id=idea_id,
                )
        elif stop is not None:
            children.append(
                OrderIntent(
                    order_ref=stop_ref(ref),
                    contract=contract,
                    side=exit_side,
                    quantity=qty,
                    order_type=OrderType.STP,
                    stop_price=stop,
                    tif=self.config.protective_tif,
                    parent_ref=ref,
                    reduce_only=True,
                )
            )
        if target is not None and not reference_series:
            children.append(
                OrderIntent(
                    order_ref=target_ref(ref),
                    contract=contract,
                    side=exit_side,
                    quantity=qty,
                    order_type=OrderType.LMT,
                    limit_price=target,
                    tif=self.config.protective_tif,
                    parent_ref=ref,
                    reduce_only=True,
                )
            )
        intent = self._new_intent(
            source,
            action,
            gate,
            ref,
            account,
            idea_id,
            now,
            contract=contract,
            side=side.value,
            quantity=qty,
            order_type="LMT",
            limit_price=str(limit),
        )
        ledger = LedgerPosition(
            idea_id=idea_id,
            symbol=contract.symbol,
            asset_class=contract.asset_class,
            contract_key=contract.contract_key,
            contract=contract.model_dump_json(),
            position_side=action.position_side,
            quantity=0,
            stop_price=str(stop) if stop is not None else None,
            target_price=str(target) if target is not None else None,
            stop_ref=stop_ref(ref) if stop is not None else None,
            target_ref=target_ref(ref) if target is not None else None,
            status="PENDING",
            updated_at=now,
            protection_series=plan.protection_series if plan else None,
            reference_key=plan.reference_contract_key if reference_series else None,
            backstop_ref=backstop_ref(ref) if plan and plan.backstop_stop else None,
            backstop_price=str(plan.backstop_stop) if plan and plan.backstop_stop else None,
            publisher_stop=str(plan.publisher_stop) if plan and plan.publisher_stop else None,
        )
        self._record(intent, [entry, *children], ledger)
        self._submit(intent, entry, children)
        return self._outcome(ref)

    @staticmethod
    def _idea_contract_problem(pos: LedgerPosition, contract: ContractRef) -> str | None:
        """A follow-up acts only on the idea's own contract (two months are never confused)."""
        if pos.contract_key and contract.contract_key != pos.contract_key:
            return "IDEA_CONTRACT_MISMATCH"
        return None

    def _plan_problem(self, plan: ExecutionPlan | None, contract: ContractRef) -> str | None:
        """A mapped action executes only in the contract the gateway decided on."""
        if plan is None:
            return None
        if self._key_for_plan(contract) != plan.execution_key:
            return CONTRACT_CHANGED
        return None

    @staticmethod
    def _key_for_plan(contract: ContractRef) -> str:
        """``Instrument.quote_key`` of a resolved contract (stocks: the symbol)."""
        if contract.sec_type == "STK":
            return contract.symbol
        month = contract.expiry or "-"
        if contract.asset_class.value == "FUTURE":
            month = month[:6]
        elif month != "-" and len(month) == 8:
            month = f"{month[:4]}-{month[4:6]}-{month[6:]}"
        strike = format(contract.strike.normalize(), "f") if contract.strike is not None else "-"
        right = {"C": "CALL", "P": "PUT"}.get(contract.right or "", "-")
        return f"{contract.asset_class.value}:{contract.symbol}:{month}:{strike}:{right}"

    def _reference_children(
        self, ref: str, contract: ContractRef, exit_side: OrderSide, qty: int,
        plan: ExecutionPlan, long: bool,
    ) -> list[OrderIntent]:
        """REFERENCE_TRIGGER: the stop and target are exits held at the broker as conditions on
        the reference series, released as market orders in the execution contract; a backstop
        stop in the execution contract (BASIS_SHIFT priced) may work beside them. All reduce-only
        children of one bracket (one-cancels-other)."""
        out = []
        for level, kind, child_ref in (
            (plan.stop, "stop", stop_ref(ref)),
            (plan.target, "target", target_ref(ref)),
        ):
            if level is None:
                continue
            out.append(
                OrderIntent(
                    order_ref=child_ref,
                    contract=contract,
                    side=exit_side,
                    quantity=qty,
                    order_type=OrderType.MKT,
                    tif=self.config.protective_tif,
                    parent_ref=ref,
                    reduce_only=True,
                    condition=_exit_condition(plan, long, level, kind),
                )
            )
        if plan.backstop_stop is not None:
            out.append(
                OrderIntent(
                    order_ref=backstop_ref(ref),
                    contract=contract,
                    side=exit_side,
                    quantity=qty,
                    order_type=OrderType.STP,
                    stop_price=plan.backstop_stop,
                    tif=self.config.protective_tif,
                    parent_ref=ref,
                    reduce_only=True,
                )
            )
        return out

    def _add(self, source, action, gate, ref, account, now) -> ExecutionOutcome:
        pos = self._open_position(action.idea_reference)
        if pos is None:
            return self._refuse(
                source, action, gate, ref, account, ["NO_OPEN_FOLLOWER_POSITION"], now
            )
        assert action.instrument is not None
        contract, problem = self._resolve_contract(action.instrument)
        if problem:
            return self._refuse(source, action, gate, ref, account, [problem], now)
        plan = gate.plan
        problem = self._plan_problem(plan, contract) or self._idea_contract_problem(pos, contract)
        if problem:
            return self._refuse(source, action, gate, ref, account, [problem], now)
        long = pos.position_side == PositionSide.LONG
        side = OrderSide.BUY if long else OrderSide.SELL
        qty = fill_quantity(
            Action.ADD, self.policy, self._as_position(pos),
            per_signal=plan.quantity if plan else None,
        )
        rules = _rule_problems(contract, qty)
        if rules:
            return self._refuse(source, action, gate, ref, account, rules, now, idea_id=pos.idea_id)
        entry_level = str(plan.execution_reference) if plan else action.entry_reference
        limit, reasons = self._entry_checks(
            contract, side, qty, entry_level, pos.idea_id, now, fixed_limit=_anchored_limit(plan),
            anchor_quote_age=_anchor_quote_age(plan),
            anchor_stop=_held_stop(plan, _dec(pos.stop_price)),
            anchor_stop_distance=_stop_spec(plan),
            risk_stop=_dec(pos.stop_price), risk_plan=plan,
            risk_backstop=_dec(pos.backstop_price), action=Action.ADD,
        )
        if reasons:
            return self._refuse(
                source, action, gate, ref, account, reasons, now, idea_id=pos.idea_id
            )
        entry = OrderIntent(
            order_ref=ref,
            contract=contract,
            side=side,
            quantity=qty,
            order_type=OrderType.LMT,
            limit_price=limit,
        )
        intent = self._new_intent(
            source,
            action,
            gate,
            ref,
            account,
            pos.idea_id,
            now,
            contract=contract,
            side=side.value,
            quantity=qty,
            order_type="LMT",
            limit_price=str(limit),
        )
        self._record(intent, [entry])
        self._submit(intent, entry, [])
        return self._outcome(ref)

    def _exit(self, source, action, gate, ref, account, now) -> ExecutionOutcome:
        """REDUCE / CLOSE: a marketable limit, priced from a fresh broker quote inside the policy
        collar and netted against every working exit before it is sent (review R1, S2)."""
        pos = self._open_position(action.idea_reference)
        if pos is None:
            return self._refuse(
                source, action, gate, ref, account, ["NO_OPEN_FOLLOWER_POSITION"], now
            )
        assert action.instrument is not None
        contract, problem = self._resolve_contract(action.instrument)
        if problem:
            return self._refuse(source, action, gate, ref, account, [problem], now)
        problem = self._plan_problem(gate.plan, contract) or self._idea_contract_problem(
            pos, contract
        )
        if problem:
            return self._refuse(source, action, gate, ref, account, [problem], now)
        try:
            qty = fill_quantity(
                action.action, self.policy, self._as_position(pos), action.close_fraction
            )
        except ValueError as exc:
            return self._refuse(source, action, gate, ref, account, [f"UNSIZEABLE_EXIT:{exc}"], now)
        long = pos.position_side == PositionSide.LONG
        side = OrderSide.SELL if long else OrderSide.BUY
        if qty > pos.quantity:
            return self._refuse(
                source, action, gate, ref, account, ["EXIT_EXCEEDS_FOLLOWER_POSITION"], now
            )
        rules = _rule_problems(contract, qty)
        if rules:
            return self._refuse(source, action, gate, ref, account, rules, now, idea_id=pos.idea_id)
        key = contract.contract_key
        try:
            held = sum(
                p.quantity for p in self.broker.positions() if p.contract.contract_key == key
            )
        except BrokerError as exc:
            self._broker_unreadable("positions", exc)
            return self._refuse(
                source, action, gate, ref, account, ["BROKER_POSITIONS_UNAVAILABLE"], now
            )
        reducible = held if long else -held
        if reducible < qty:
            return self._refuse(
                source,
                action,
                gate,
                ref,
                account,
                [f"EXIT_EXCEEDS_BROKER_POSITION:{reducible}<{qty}"],
                now,
            )
        limit, problem = self._exit_limit(contract, side, now)
        if problem:
            detail = (
                f"{action.action.value} {qty} of {pos.idea_id} not sent: {problem}; the protective "
                "stop at the broker remains the protection"
            )
            self.store.raise_exception(
                now, EXIT_WITHOUT_QUOTE, detail, idea_id=pos.idea_id, order_ref=ref
            )
            return self._refuse(
                source, action, gate, ref, account, [EXIT_WITHOUT_QUOTE, problem], now,
                idea_id=pos.idea_id,
            )
        order = OrderIntent(
            order_ref=ref,
            contract=contract,
            side=side,
            quantity=qty,
            order_type=OrderType.LMT,
            limit_price=limit,
            reduce_only=True,
        )
        intent = self._new_intent(
            source,
            action,
            gate,
            ref,
            account,
            pos.idea_id,
            now,
            contract=contract,
            side=side.value,
            quantity=qty,
            order_type="LMT",
            limit_price=str(limit),
        )
        self._record(intent, [order], role=Role.EXIT)
        self._submit_exit(self.store.intent(ref), order)
        return self._outcome(ref)

    def _modify(self, source, action, gate, ref, account, now) -> ExecutionOutcome:
        pos = self._open_position(action.idea_reference)
        if pos is None:
            return self._refuse(
                source, action, gate, ref, account, ["NO_OPEN_FOLLOWER_POSITION"], now
            )
        if action.stop_price is not None and pos.stop_ref is None:
            return self._refuse(
                source, action, gate, ref, account, ["NO_PROTECTIVE_STOP_TO_AMEND"], now
            )
        if action.target_price is not None and pos.target_ref is None:
            return self._refuse(
                source, action, gate, ref, account, ["NO_TARGET_ORDER_TO_AMEND"], now
            )
        contract = _contract_from(pos.contract)
        plan = gate.plan
        if plan is None:
            stop, target = action.stop_price, action.target_price
        else:  # the gateway's levels, in the series the idea's protection lives in
            stop = str(plan.stop) if plan.stop is not None else None
            target = str(plan.target) if plan.target is not None else None
            if (plan.protection_series == "REFERENCE") != (pos.protection_series == "REFERENCE"):
                return self._refuse(
                    source, action, gate, ref, account, ["PROTECTION_SERIES_MISMATCH"], now,
                    idea_id=pos.idea_id,
                )
            if pos.backstop_ref and stop is not None and plan.backstop_stop is None:
                return self._refuse(
                    source, action, gate, ref, account, ["BACKSTOP_NOT_PRICED"], now,
                    idea_id=pos.idea_id,
                )
            if contract is not None and self._key_for_plan(contract) != plan.execution_key:
                return self._refuse(
                    source, action, gate, ref, account, [CONTRACT_CHANGED], now,
                    idea_id=pos.idea_id,
                )
        if contract is not None:
            reference_series = pos.protection_series == "REFERENCE"
            rules = _rule_problems(
                contract,
                None,
                stop=None if reference_series else _dec(stop),
                target=None if reference_series else _dec(target),
                backstop=plan.backstop_stop if plan else None,
            )
            if rules:
                return self._refuse(
                    source, action, gate, ref, account, rules, now, idea_id=pos.idea_id
                )
        intent = self._new_intent(
            source,
            action,
            gate,
            ref,
            account,
            pos.idea_id,
            now,
            contract=contract,
            quantity=0,
            stop_price=stop,
            target_price=target,
            plan=plan.model_dump_json() if plan else None,
        )
        with self.store.tx() as c:
            self.store.insert_intent(c, intent)
            self.store.log(
                now,
                "INTENT_RECORDED",
                order_ref=ref,
                idea_id=pos.idea_id,
                c=c,
                action="MODIFY",
                stop=stop,
                target=target,
                backstop=str(plan.backstop_stop) if plan and plan.backstop_stop else None,
                basis=str(plan.basis_value) if plan and plan.basis_value is not None else None,
                gate=gate.reasons,
            )
        if plan is not None and plan.protective_levels_kept:
            # The publisher tightened, but a broker-side level would have loosened: the working
            # level is kept (the plan says which) and a human sees the divergence.
            self.store.raise_exception(
                now, PROTECTIVE_LEVEL_NOT_LOOSENED, "; ".join(plan.protective_levels_kept),
                idea_id=pos.idea_id, order_ref=ref,
            )
        self._apply_modify(self.store.intent(ref))
        return self._outcome(ref)

    # ================================================================== submission and recovery

    def _submit(self, intent: Intent, entry: OrderIntent, children: list[OrderIntent]) -> None:
        if self._halt_blocks(intent) or self._paper_only_blocks(intent):
            return
        attempt = self.store.intent(intent.order_ref).attempts + 1
        self.store.mark_submitted(intent.order_ref, self.clock())
        self.store.log(
            self.clock(),
            "SUBMIT",
            order_ref=intent.order_ref,
            idea_id=intent.idea_id,
            attempt=attempt,
            children=[c.order_ref for c in children],
        )
        try:
            acks = self.broker.submit(entry, children)
        except AckLost as exc:
            # Unknown outcome: look up now (adopt if visible); "no trace" waits for the settle.
            self._mark_unresolved(intent, "ACK_LOST", str(exc))
            self._resolve(self.store.intent(intent.order_ref))
            return
        except BrokerError as exc:
            self._submit_failed(intent, str(exc))
            return
        self.store.log(
            self.clock(),
            "ACK",
            order_ref=intent.order_ref,
            idea_id=intent.idea_id,
            orders={a.order_ref: a.status.value for a in acks},
        )
        self._adopt(intent, acks, [])

    # ================================================================== exit netting

    def _submit_exit(self, intent: Intent, order: OrderIntent) -> None:
        """Send a REDUCE / CLOSE only once the idea's working exit quantity is netted (review R1):
        working entry and add orders are cancelled and confirmed first (R6), a CLOSE cancels the
        earlier resting exits, and the protective children are resized (or cancelled) so that
        children + resting exits + this exit never exceed the position. Any step that cannot be
        confirmed at the broker means nothing is sent and EXIT_NOT_NETTED is opened."""
        if self._halt_blocks(intent):
            return
        problems = self._net_exit(intent)
        if problems:
            if any(pr.startswith(UNCONFIRMED_EXIT_WOULD_OVERCOMMIT) for pr in problems):
                # Raised before the refusal (round 3, N-g): a crash between the two cannot lose
                # it (a restart sends the recorded exit through the same checks again).
                self._alert_refused_beside_unconfirmed(intent, problems)
            self._exit_not_netted(intent, problems)
            return
        if self.config.exit_price_policy == "TOUCH":
            order = self._price_after_netting(intent, order)
            if order is None:
                return
        self._submit(intent, order, [])

    def _alert_refused_beside_unconfirmed(self, intent: Intent, problems: list[str]) -> None:
        """The owner's decision on review c20a: the exit was refused because an earlier exit that
        may still work (its cancel unconfirmed, or settled without proof of its end) could, with
        it, exceed the position. If that leaves shares of the idea without a working stop,
        EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT opens at once (it is alerted when it opens), led by
        the quantity without a stop, the unresolved order and the action; journaled once. Called
        before the refusal is recorded (round 3, N-g)."""
        now = self.clock()
        idea = intent.idea_id
        pos = self.store.position(idea)
        if pos is None or pos.quantity <= 0:
            return
        exit_side = OrderSide.SELL if pos.position_side == PositionSide.LONG else OrderSide.BUY
        try:
            stop = next((o for o in self.broker.open_orders() if o.order_ref == pos.stop_ref),
                        None) if pos.stop_ref else None
        except BrokerError:
            stop = None  # unreadable: no working stop is assumed
        covered = stop.remaining if stop is not None and stop.working \
            and stop.status != OrderStatus.PENDING_CANCEL and stop.side == exit_side else 0
        uncovered = max(pos.quantity - covered, 0)
        if not uncovered:
            return
        exclude = {intent.order_ref}
        live = {**self._unknown_exits(idea_id=idea, exclude=exclude),
                **self._maybe_live_exits(idea_id=idea, exclude=exclude)} \
            or {**self._unknown_exits(like=intent, exclude=exclude),
                **self._maybe_live_exits(like=intent, exclude=exclude)}
        unresolved = {r: q for r, (q, _, _) in live.items()}
        refs = ", ".join(f"{r} ({q} unfilled; {w})" for r, (q, w, _) in sorted(live.items()))
        may = min(sum(unresolved.values()), pos.quantity)
        # The release (worker B, the owner's decision 3) applies to an exit of unknown outcome or
        # one settled and not proven ended; it is named by its phrase.
        releasable = [r for r, (_, w, _) in sorted(live.items())
                      if w.startswith(("its outcome is unknown", "settled"))
                      and self._release_applies(self.store.intent(r))]
        release = ("If no client has it at the broker and the position is intact, release it: "
                   + ", ".join(release_phrase(r) for r in releasable) + ". ") if releasable else ""
        detail = (
            f"{uncovered} of {pos.quantity} {pos.symbol} held by {idea} WITHOUT a working stop. "
            f"Unresolved order: {refs or 'see EXIT_NOT_NETTED'}. "
            "Action: check that order at the broker now, for every client (completed orders "
            "included); cancel it there by hand if it still works. " + release
            + f"A sale by hand while it may still work can leave the account short by up to "
            f"{may}: if you sell by hand, cancel it first, then attribute your execution "
            f"({attribute_hint(idea)}). Why: the publisher's "
            f"{intent.action.value} {intent.quantity} ({intent.order_ref}) was refused (nothing "
            "sent) because, with that order, it could exit more than is held and open a "
            "position on the other side (the owner's rule: the publisher's exit may be missed "
            "rather than risk that). Normal processing resumes once the broker's evidence or the "
            "release resolves that order. Clears when no such order is counted any more and the "
            "bot's stop covers every share, or when the idea is flat.")
        if self.store.raise_exception(now, EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT, detail,
                                      idea_id=idea, order_ref=intent.order_ref):
            self.store.log(now, EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT, order_ref=intent.order_ref,
                           idea_id=idea, held=pos.quantity, uncovered=uncovered,
                           unresolved=unresolved, problems=problems,
                           rule="an exit beside an exit whose cancel is unconfirmed is refused; "
                           "shares without a working stop are alerted at once")

    def _price_after_netting(self, intent: Intent, order: OrderIntent) -> OrderIntent | None:
        """Touch mode (owner: "use the fresh executable bid as the initial price"): the stop is out
        of the way now, so the limit is priced again, immediately before the submission, from a
        usable quote read now (the same rule: accepted quality, both sides, no older than
        ``max_quote_age_seconds``), for at most ``EXIT_REQUOTE_SECONDS``. The intent's limit becomes
        the price actually sent. None usable: nothing is sent, the intent ends REFUSED with
        EXIT_WITHOUT_QUOTE / AFTER_NETTING, and the sync after it places the stop again."""
        deadline = time.monotonic() + EXIT_REQUOTE_SECONDS
        reads = 0
        while True:
            reads += 1
            limit, problem = self._exit_limit(order.contract, order.side, self.clock())
            if problem is None or time.monotonic() >= deadline:
                break
            time.sleep(EXIT_REQUOTE_INTERVAL_SECONDS)
        now = self.clock()
        if problem is not None:
            self.store.set_state(intent.order_ref, IntentState.REFUSED, now,
                                 reasons=[EXIT_WITHOUT_QUOTE, "AFTER_NETTING", problem])
            for row in self.store.orders(intent.order_ref):
                self.store.update_order(row.order_ref, now, status="NotSubmitted")
            detail = (f"{intent.action.value} {intent.quantity} of {intent.idea_id} not sent: no "
                      f"usable quote in {reads} read(s) after the netting ({problem}); the stop "
                      "cancelled for it is placed again")
            self.store.raise_exception(now, EXIT_WITHOUT_QUOTE, detail, idea_id=intent.idea_id,
                                       order_ref=intent.order_ref)
            self.store.log(now, EXIT_WITHOUT_QUOTE, order_ref=intent.order_ref,
                           idea_id=intent.idea_id, problem=problem, reads=reads,
                           rule="touch exit: priced after the netting; no usable quote, not sent")
            self.sync()  # terminal now: the stop is placed again (bounded exit mode)
            return None
        before = intent.limit_price
        self.store.set_intent_limit(intent.order_ref, str(limit), now)
        row = self.store.order(intent.order_ref)
        self.store.update_order(intent.order_ref, now, status=row.status, limit_price=str(limit))
        self.store.log(now, "EXIT_PRICED_AFTER_NETTING", order_ref=intent.order_ref,
                       idea_id=intent.idea_id, before_netting=before, sent=str(limit), reads=reads,
                       rule="touch exit: the limit sent is the bid read after the stop was cancelled")
        return order.model_copy(update={"limit_price": limit})

    def _net_exit(self, intent: Intent) -> list[str]:
        idea = intent.idea_id
        pos = self.store.position(idea)
        if pos is None or pos.quantity <= 0:
            return ["NO_OPEN_FOLLOWER_POSITION"]
        before = pos.quantity
        try:
            open_by_ref = {o.order_ref: o for o in self.broker.open_orders()}
        except BrokerError:
            return ["BROKER_OPEN_ORDERS_UNAVAILABLE"]
        rows = [r for r in self.store.orders() if r.idea_id == idea]
        for r in rows:  # R6: an entry or add still working would reopen what this exit closes
            if (
                r.role == Role.ENTRY
                and r.order_ref in open_by_ref
                and not self._cancel_confirmed(r.order_ref, idea, "working entry before an exit")
            ):
                return [f"ENTRY_CANCEL_UNCONFIRMED:{r.order_ref}"]
        replaced: set[str] = set()
        for r in rows:  # a CLOSE replaces every earlier resting exit of the idea
            if (
                intent.action == Action.CLOSE
                and r.role == Role.EXIT
                and r.intent_ref != intent.order_ref
                and r.order_ref in open_by_ref
            ):
                if not self._cancel_confirmed(r.order_ref, idea, "replaced by a close"):
                    return [f"EXIT_CANCEL_UNCONFIRMED:{r.order_ref}"]
                replaced.add(r.intent_ref)
        # Default mode, the owner's decisions on c20a and on settlement (round 3, S-A, S-B, B2):
        # THIS idea's exits that may still work although their intent has ended (an unconfirmed
        # cancel, a settlement not proven) count as committed too, against THIS idea's position.
        # Checked before the sync below (whose upkeep would already count this exit and size the
        # stop down), so a refusal leaves the protection as it was. When such exits make the
        # difference, the code says so and the owner's alert follows (``_submit_exit``).
        # Rule R (decision 5 of DECIDED 61): an exit of unknown outcome of this idea is such an
        # exit as well (the store already counts it); the refusal then carries the owner's code
        # and alert instead of the plain EXIT_EXCEEDS_UNCOMMITTED_POSITION.
        live = {**self._unknown_exits(idea_id=idea, exclude=replaced | {intent.order_ref}),
                **self._maybe_live_exits(idea_id=idea, exclude=replaced | {intent.order_ref})}
        if live:
            committed = self.store.committed_exit_quantity(idea, exclude_ref=intent.order_ref)
            extra = sum(q for q, _, counted in live.values() if not counted)
            mine = sum(q for q, _, counted in live.values() if counted)
            if pos.quantity - committed - extra - intent.quantity < 0 \
                    and pos.quantity - (committed - mine) - intent.quantity >= 0:
                return [self._beside_code(live, intent.quantity, pos.quantity)]
        # Apply anything that filled meanwhile; the children are resized to what stays uncommitted.
        if not self.sync():
            return ["BROKER_UNREADABLE"]
        pos = self.store.position(idea)
        if pos.quantity != before:
            return [f"EXIT_NETTING_POSITION_CHANGED:{before}->{pos.quantity}"]
        committed = self.store.committed_exit_quantity(idea, exclude_ref=intent.order_ref)
        extra = sum(q for q, _, counted in self._maybe_live_exits(
            idea_id=idea, exclude=replaced | {intent.order_ref}).values() if not counted)
        left = pos.quantity - committed - extra - intent.quantity
        if left < 0:
            return [(f"EXIT_EXCEEDS_UNCOMMITTED_POSITION:{pos.quantity}-{committed + extra}"
                    f"<{intent.quantity}")]
        try:
            open_by_ref = {o.order_ref: o for o in self.broker.open_orders()}
        except BrokerError:
            return ["BROKER_OPEN_ORDERS_UNAVAILABLE"]
        for ref in (pos.stop_ref, pos.target_ref, pos.backstop_ref):
            o = open_by_ref.get(ref) if ref else None
            if o is None:
                continue
            if left == 0:
                if not self._cancel_confirmed(ref, idea, "position fully committed to exits"):
                    return [f"PROTECTIVE_CANCEL_UNCONFIRMED:{ref}"]
                # Both exit modes: the live exits owe the idea this order back if they end
                # without flattening it (``_settle_ended_exits``).
                self._mark_stop_cancelled_for_exits(idea, ref)
            elif o.remaining > left and not self._resize_confirmed(o, left, idea):
                return [f"PROTECTIVE_RESIZE_UNCONFIRMED:{ref}"]
        # A cancel or resize can lose the race with a fill: only an unchanged position may exit.
        if not self.sync():
            return ["BROKER_UNREADABLE"]
        after = self.store.position(idea).quantity
        if after != before:
            return [f"EXIT_NETTING_POSITION_CHANGED:{before}->{after}"]
        return self._account_exit_check(intent, exclude=frozenset(replaced))

    def _maybe_live_exits(self, *, idea_id: str | None = None, like: Intent | None = None,
                          exclude: set[str] | frozenset[str] = frozenset()
                          ) -> dict[str, tuple[int, str, bool]]:
        """Default mode: the exits that may still work at the broker although their intent has
        ended, each as (last known unfilled quantity, why, already counted by the store):
        * the owner's decision on review c20a: an exit whose cancel is unconfirmed (an open
          EXIT_CANCEL_UNCONFIRMED of review S1, or SURPLUS_EXIT_CANCEL_UNCONFIRMED); for a
          surplus record at least the remaining journaled on its last surplus row (round 3,
          S-B: the surplus order of an exit that has already filled still counts);
        * the owner's settlement rule (round 3, B2): an exit settled NOT_AT_BROKER or CANCELLED
          whose end the broker has not proven (SETTLED_EXIT_END_PROVEN).
        An exit the store already counts as committed (recorded, unresolved or working) is
        listed with ``counted`` True: used to say why an exit is refused, never counted twice.
        ``idea_id``: that idea's exits; ``like``: the exits on ``like``'s contract and side (the
        account check). Empty in the bounded mode (its own EXIT_CANCEL_UNCONFIRMED keeps its exit
        WORKING, already counted)."""
        if self.config.exit_validity_seconds is not None:
            return {}
        records = self._live_records if self._live_records is not None \
            else self.store.open_exception_refs(LIVE_RECORD_KINDS)
        why: dict[str, str] = {}
        for kind, _, ref in records:
            if ref:
                why[ref] = ("its surplus cancel is unconfirmed" if kind ==
                            SURPLUS_EXIT_CANCEL_UNCONFIRMED else "its cancel is unconfirmed")
        for ref in self._settled_open:
            if self.release_taken_effect(ref):
                continue  # the owner's release took effect (decision 61): it no longer counts
            why.setdefault(ref, "settled by you; the broker has not shown that it ended")
        refs = set(why) - set(exclude)
        if not refs:
            return {}
        marks = self._refresh_exit_marks()
        live_states = UNRESOLVED_STATES | {IntentState.WORKING}
        out: dict[str, tuple[int, str, bool]] = {}
        for i in self.store.intents_for(refs):
            if i.action not in (Action.REDUCE, Action.CLOSE):
                continue
            if idea_id is not None and i.idea_id != idea_id:
                continue
            if like is not None and (i.side != like.side or (i.contract_key or i.symbol)
                                     != (like.contract_key or like.symbol)):
                continue
            ref = i.order_ref
            counted = i.state in live_states
            if why[ref].startswith("settled") and not counted \
                    and i.state != IntentState.CANCELLED:
                # Counted only for its settlement, which the broker has since contradicted (it
                # filled): no longer. An open unconfirmed-cancel record still counts it (S-B).
                continue
            left = max(i.quantity - self.store.filled_quantity(ref), 0)
            if why[ref].startswith("its surplus") and ref in marks:
                left = max(left, marks[ref].surplus_left)
            if left:
                out[ref] = (left, why[ref], counted)
        return out

    @staticmethod
    def _beside_code(live: dict[str, tuple[int, str, bool]], quantity: int, held: int) -> str:
        """The problem code of an exit refused because exits that may still work, with it, could
        exceed the position (the owner's decision on review c20a; the alert follows it)."""
        return (f"{UNCONFIRMED_EXIT_WOULD_OVERCOMMIT}:"
                + ",".join(f"{r}={q}" for r, (q, _, _) in sorted(live.items()))
                + f"+{quantity}>{held}")

    def _account_exit_check(self, intent: Intent, exclude: frozenset[str] = frozenset()
                            ) -> list[str]:
        """Broker truth: every working order on the exit side of this instrument (one-cancels-other
        siblings once, at the larger remaining), plus exits of unknown outcome, plus this exit,
        within the broker position. Never relies on a broker-side reduce-only clamp. Default
        mode (the owner's decisions on c20a and on settlement): an exit that may still work
        although its intent has ended (``_maybe_live_exits`` on this contract and side) counts
        with its last known unfilled quantity when it is not listed, not already counted as of
        unknown outcome, and not one this exit's netting has just cancelled and confirmed
        (``exclude``). When such exits make the difference the code says so (round 3, S-A), so
        the owner's alert follows."""
        key = self._key_of(intent.symbol, self.store.position(intent.idea_id).asset_class,
                           intent.contract_key)
        try:
            held = sum(
                p.quantity for p in self.broker.positions() if p.contract.contract_key == key
            )
            working = [
                o for o in self.broker.open_orders()
                if o.contract.contract_key == key and o.side.value == intent.side
            ]
        except BrokerError:
            return ["BROKER_POSITIONS_UNAVAILABLE"]
        reducible = held if intent.side == OrderSide.SELL.value else -held
        groups: dict[str, int] = {}
        for o in working:
            key = o.parent_ref or o.order_ref
            groups[key] = max(groups.get(key, 0), o.remaining)
        visible = {o.order_ref for o in working}
        pending = [
            i for i in self.store.intents(UNRESOLVED_STATES)
            if i.action in (Action.REDUCE, Action.CLOSE)
            and (i.contract_key or i.symbol) == (intent.contract_key or intent.symbol)
            and i.order_ref not in visible
            and i.order_ref != intent.order_ref
        ]
        unknown = sum(max(i.quantity - self.store.filled_quantity(i.order_ref), 0)
                      for i in pending)
        counted = {i.order_ref for i in pending} | visible | exclude
        live = {**self._unknown_exits(like=intent, exclude=exclude | {intent.order_ref}),
                **self._maybe_live_exits(like=intent, exclude=exclude | {intent.order_ref})}
        extra = sum(q for r, (q, _, _) in live.items() if r not in counted)
        committed = sum(groups.values()) + unknown + extra
        if committed + intent.quantity > reducible:
            # The part of ``committed`` that only those exits make up.
            theirs = extra + sum(
                max(i.quantity - self.store.filled_quantity(i.order_ref), 0)
                for i in pending if i.order_ref in live) + sum(
                v for g, v in groups.items() if g in live)
            if live and committed - theirs + intent.quantity <= reducible:
                return [self._beside_code(live, intent.quantity, reducible)]
            return [f"EXIT_WOULD_OVERCOMMIT:{committed}+{intent.quantity}>{reducible}"]
        return []

    def _confirm(self, predicate) -> bool:
        for attempt in range(self.config.confirm_attempts):
            if attempt and self.config.confirm_wait_seconds:
                time.sleep(self.config.confirm_wait_seconds)
            try:
                if predicate({o.order_ref: o for o in self.broker.open_orders()}):
                    return True
            except BrokerError:
                continue
        return False

    def _cancel_confirmed(self, ref: str, idea_id: str, reason: str) -> bool:
        """Cancel a working order and confirm it has left the broker's working orders and reached a
        terminal state (cancelled, or filled if the cancel lost the race)."""
        now = self.clock()
        try:
            self.broker.cancel(ref)
        except OrderNotFound:
            pass  # no longer working: confirmed below
        except BrokerError as exc:
            self.store.log(now, "CANCEL_FAILED", order_ref=ref, idea_id=idea_id, error=str(exc))
            return False

        def gone(open_by_ref) -> bool:
            if ref in open_by_ref:
                return False
            return any(o.order_ref == ref for o in self.broker.completed_orders())

        if self._confirm(gone):
            self.store.log(self.clock(), "CANCEL_CONFIRMED", order_ref=ref, idea_id=idea_id,
                           reason=reason)
            return True
        self.store.log(self.clock(), "CANCEL_UNCONFIRMED", order_ref=ref, idea_id=idea_id,
                       reason=reason)
        return False

    def _resize_confirmed(self, o: BrokerOrder, left: int, idea_id: str) -> bool:
        try:
            self.broker.modify(o.order_ref, quantity=o.filled_quantity + left)
        except BrokerError as exc:
            self.store.log(self.clock(), "PROTECTIVE_RESIZE_FAILED", order_ref=o.order_ref,
                           idea_id=idea_id, error=str(exc))
            return False

        def sized(open_by_ref) -> bool:
            x = open_by_ref.get(o.order_ref)
            return (
                x is not None and x.remaining == left and x.status != OrderStatus.PENDING_CANCEL
            )

        if self._confirm(sized):
            self.store.log(self.clock(), "PROTECTIVE_RESIZED", order_ref=o.order_ref,
                           idea_id=idea_id, before=o.remaining, after=left, confirmed=True)
            return True
        self.store.log(self.clock(), "PROTECTIVE_RESIZE_UNCONFIRMED", order_ref=o.order_ref,
                       idea_id=idea_id, wanted=left)
        return False

    def _exit_not_netted(self, intent: Intent, problems: list[str]) -> None:
        now = self.clock()
        self.store.set_state(
            intent.order_ref, IntentState.REFUSED, now, reasons=[EXIT_NOT_NETTED, *problems]
        )
        for row in self.store.orders(intent.order_ref):
            self.store.update_order(row.order_ref, now, status="NotSubmitted")
        detail = f"{intent.action.value} {intent.quantity} not sent: {problems}"
        self.store.raise_exception(
            now, EXIT_NOT_NETTED, detail, idea_id=intent.idea_id, order_ref=intent.order_ref
        )
        self.store.log(
            now,
            EXIT_NOT_NETTED,
            order_ref=intent.order_ref,
            idea_id=intent.idea_id,
            problems=problems,
            rule="working exits could not be netted against the position: nothing sent",
        )
        self.sync()  # the intent is terminal now: children are sized back to the position

    # ================================================================== submission helpers

    def _mark_unresolved(self, intent: Intent, event: str, error: str) -> None:
        self.store.set_state(
            intent.order_ref, IntentState.UNRESOLVED, self.clock(), broker_status="Unknown"
        )
        self.store.log(
            self.clock(),
            event,
            order_ref=intent.order_ref,
            idea_id=intent.idea_id,
            error=error,
            rule="outcome unknown: look up by order_ref before any resend",
        )

    def _resolve(self, intent: Intent) -> None:
        """Look the order up at the broker; adopt what is found; resend only on a no-trace."""
        if intent.action == Action.MODIFY:
            self._apply_modify(intent, recovering=True)
            return
        try:
            open_orders = self.broker.open_orders()
            fills = self.broker.executions()
            completed = self.broker.completed_orders(since=intent.created_at - COMPLETED_LOOKBACK)
        except BrokerError as exc:
            self._mark_unresolved(intent, "LOOKUP_FAILED", str(exc))
            self._broker_unreadable("lookup", exc)
            return
        rows = self.store.orders(intent.order_ref)
        refs = {r.order_ref for r in rows}
        found_open = [o for o in open_orders if o.order_ref in refs]
        found_fills = [f for f in fills if f.order_ref in refs]
        # A ref still working wins over an older terminal row under the same ref (a resend).
        working_refs = {o.order_ref for o in found_open}
        found_done = [
            o for o in completed if o.order_ref in refs and o.order_ref not in working_refs
        ]
        default_exit = self.config.exit_validity_seconds is None \
            and intent.action in (Action.REDUCE, Action.CLOSE)
        if found_open or found_fills or found_done:
            if default_exit and self._partial_evidence_unchanged(intent, found_open, found_fills,
                                                                  found_done):
                # The owner's decision 6 (case D of proof P2): the exit's own executions show
                # part of it, its order row is not shown, and nothing has changed since the last
                # adoption. Nothing is journaled, adopted or synced again for it (the cycle's own
                # sync still applies any new fill and reads the position); only the lookup
                # horizon is checked. A new execution or the order's row appearing is a change.
                since = (self.clock() - intent.submitted_at).total_seconds() \
                    if intent.submitted_at is not None else 0.0
                if since > self.config.lookup_horizon_seconds:
                    self._beyond_horizon(intent, sorted(refs), since)
                return
            if self.store.resolve_exceptions(
                self.clock(), UNKNOWN_OUTCOME_ENTRY_NOT_RESENT, idea_id=intent.idea_id,
                order_ref=intent.order_ref,
            ):
                self.store.log(
                    self.clock(), "UNKNOWN_OUTCOME_SETTLED", order_ref=intent.order_ref,
                    idea_id=intent.idea_id, rule="the order appeared at the broker: adopted",
                )
            self.store.log(
                self.clock(),
                "ADOPTED_FROM_BROKER",
                order_ref=intent.order_ref,
                idea_id=intent.idea_id,
                open_orders=[o.order_ref for o in found_open],
                executions=[f.exec_id for f in found_fills],
                completed_orders={o.order_ref: o.status.value for o in found_done},
                rule="order found by order_ref; adopted, not resent",
            )
            self._adopt(intent, [*found_done, *found_open], found_fills)
            if default_exit and self.store.intent(intent.order_ref).state \
                    not in UNRESOLVED_STATES and self.store.resolve_exceptions(
                        self.clock(), UNKNOWN_OUTCOME_EXIT_NOT_RESENT, idea_id=intent.idea_id,
                        order_ref=intent.order_ref):
                # Rule R: the record resolves only once the broker's evidence settles the order
                # (listed working, its fills cover it, or its terminal row); executions that
                # show part of it with no row leave it open (case D).
                self.store.log(
                    self.clock(), "UNKNOWN_OUTCOME_SETTLED", order_ref=intent.order_ref,
                    idea_id=intent.idea_id, rule="the order appeared at the broker: adopted",
                )
            return
        now = self.clock()
        if intent.attempts > 0 and intent.submitted_at is not None:
            since = (now - intent.submitted_at).total_seconds()
            if since > self.config.lookup_horizon_seconds:
                self._beyond_horizon(intent, sorted(refs), since)
                return
            if intent.action in (Action.OPEN, Action.ADD):
                self._entry_not_resent(intent, sorted(refs), since)
                return
            if self.config.exit_validity_seconds is not None:
                self._exit_not_resent(intent, sorted(refs), since)
                return
            marks = self._exit_marks_of(intent)
            if EXIT_NOT_RESENT in marks.events:
                # Review S2: held back for good; adopted if it appears, else settled. Review
                # round 2, S2: if it was adopted and then hidden again, its record had resolved
                # on the adoption; it opens again here with the same reason (idempotent while
                # open, journaled only when it newly opens), so the instrument stays blocked.
                self._hold_exit_back(intent, sorted(refs), marks.revived > 0,
                                     marks.not_resent_why or "CANCEL_NOT_CONFIRMED",
                                     intent.attempts)
                return
            lookups = self._no_trace_lookups(intent, now, since)
            span = (lookups[-1] - lookups[0]).total_seconds()
            if (
                since < self.config.settle_seconds
                or len(lookups) < self.config.exit_no_trace_lookups
                or span < self.config.settle_seconds
            ):
                self.store.log(
                    now,
                    "LOOKUP_NOT_SETTLED",
                    order_ref=intent.order_ref,
                    idea_id=intent.idea_id,
                    seconds_since_submit=round(since, 3),
                    settle_seconds=self.config.settle_seconds,
                    no_trace_lookups=len(lookups),
                    needed=self.config.exit_no_trace_lookups,
                    rule=(
                        "exit: resent only after the settle period and enough consecutive "
                        "no-trace lookups spread over it"
                    ),
                )
                return
        if intent.attempts >= self.config.max_submit_attempts:
            # Journaled once; the intent's age keeps counting so reconcile reports it stuck.
            if not any(
                e.event == "NO_TRACE_RESEND_BUDGET_EXHAUSTED"
                for e in self.store.journal(intent.order_ref)
            ):
                self._mark_unresolved(
                    intent,
                    "NO_TRACE_RESEND_BUDGET_EXHAUSTED",
                    f"{intent.attempts} submissions already made",
                )
            if intent.action in (Action.REDUCE, Action.CLOSE) \
                    and self.config.exit_validity_seconds is None:
                # Review S2 (Q3, Q5): held back for good with one record for the operator, and
                # no lookup row per cycle from now on (before: a NO_TRACE_LOOKUP row every cycle
                # and no record at all).
                self._hold_exit_back(intent, sorted(refs), False, "RESEND_BUDGET_EXHAUSTED",
                                     intent.attempts)
            return
        if intent.action in (Action.OPEN, Action.ADD):
            problems = self._resend_checks(intent, now)
            if problems:
                self._expire(intent, sorted(refs), problems)
                return
        elif intent.attempts > 0 and self.config.exit_validity_seconds is None:
            # Rule R (DECIDED 61, decision 1): a submitted exit of unknown outcome is never sent
            # again under its ref. The cancel is still asked (it is what turns a hidden original
            # into a visible ended one); whatever the answer, nothing is sent.
            self._original_cancelled_before_resend(intent, sorted(refs), now)
            return
        elif self._replacement_withdrawn(intent):
            return  # rule R: a recorded replacement the publisher's exit no longer needs
        elif (now - intent.created_at).total_seconds() > self.config.max_exit_intent_age_seconds:
            if not self._reprice_exit(intent, now):
                return
            rows = self.store.orders(intent.order_ref)
        self.store.log(
            now,
            "NO_TRACE_AT_BROKER",
            order_ref=intent.order_ref,
            idea_id=intent.idea_id,
            checked=sorted(refs),
            attempts=intent.attempts,
            rule=(
                "open_orders, executions and completed_orders show no order or fill for this ref; "
                "resubmitting"
            ),
        )
        entry, children = self._rebuild(intent, rows)
        if intent.action in (Action.REDUCE, Action.CLOSE):
            self._submit_exit(intent, entry)
        else:
            self._submit(intent, entry, children)

    def _no_trace_lookups(self, intent: Intent, now: datetime, since: float) -> list[datetime]:
        """Journal this no-trace lookup and return the times of the consecutive no-trace lookups
        since the last submission (a failed lookup breaks the run)."""
        self.store.log(
            now, "NO_TRACE_LOOKUP", order_ref=intent.order_ref, idea_id=intent.idea_id,
            seconds_since_submit=round(since, 3),
        )
        times = []
        for e in reversed(self.store.journal(intent.order_ref)):
            if e.event in ("SUBMIT", "LOOKUP_FAILED", RESEND_CANCEL_REQUESTED):
                break
            if e.event == "NO_TRACE_LOOKUP":
                times.append(e.at)
        return sorted(times)

    def _entry_not_resent(self, intent: Intent, checked: list[str], since: float) -> None:
        """Review F5: a submitted entry or add of unknown outcome is never resent. It stays
        UNRESOLVED and is looked up again on every cycle; after the settle period an exception asks
        a human to settle it, and new exposure in its instrument stays blocked meanwhile."""
        now = self.clock()
        if since < self.config.settle_seconds:
            self.store.log(
                now,
                "LOOKUP_NOT_SETTLED",
                order_ref=intent.order_ref,
                idea_id=intent.idea_id,
                seconds_since_submit=round(since, 3),
                settle_seconds=self.config.settle_seconds,
                rule="no trace yet; stays UNRESOLVED and is looked up again later",
            )
            return
        detail = (
            f"submitted {since:.0f} s ago, outcome unknown, no trace of {checked} yet; an entry or "
            "add is never resent automatically. It is looked up every cycle and adopted if it "
            "appears; new exposure in this instrument is blocked until then."
        )
        if self.store.raise_exception(
            now, UNKNOWN_OUTCOME_ENTRY_NOT_RESENT, detail, idea_id=intent.idea_id,
            order_ref=intent.order_ref,
        ):
            self.store.log(
                now, UNKNOWN_OUTCOME_ENTRY_NOT_RESENT, order_ref=intent.order_ref,
                idea_id=intent.idea_id, checked=checked,
                rule="unknown outcome: an entry or add is never resent",
            )

    def _exit_not_resent(self, intent: Intent, checked: list[str], since: float) -> None:
        """Bounded exit mode (``exit_validity_seconds`` set; owner: "never submit another exit
        while the previous order's outcome is unknown"): a submitted exit of unknown outcome is
        never resent, whatever the no-trace lookups show. It stays UNRESOLVED, is adopted if it
        appears at the broker, and after the settle period EXIT_OUTCOME_UNKNOWN asks a human. It
        still counts as committed, so no protective stop is placed beside it."""
        now = self.clock()
        if since < self.config.settle_seconds:
            return
        detail = (
            f"{intent.action.value} {intent.quantity} submitted {since:.0f} s ago, outcome unknown, "
            f"no trace of {checked} yet; in bounded exit mode an exit is never resent. It may "
            "still be working or may have filled; the idea may hold a share without a protective "
            "stop until a human settles it."
        )
        if self.store.raise_exception(
            now, EXIT_OUTCOME_UNKNOWN, detail, idea_id=intent.idea_id, order_ref=intent.order_ref,
        ):
            self.store.log(now, EXIT_OUTCOME_UNKNOWN, order_ref=intent.order_ref,
                           idea_id=intent.idea_id, checked=checked,
                           rule="bounded exit mode: an exit of unknown outcome is never resent")

    # ================================================================== rule R (default exit mode)

    def _partial_evidence_unchanged(self, intent: Intent, found_open: list, found_fills: list,
                                    found_done: list) -> bool:
        """Case D of the owner's proof P2 (decision 6 of DECIDED 61): an exit of unknown outcome
        whose own executions show part of it while its order row is in neither the open nor the
        completed orders, with exactly the executions its last adoption (ADOPTED_FROM_BROKER)
        recorded. Nothing has changed: nothing is journaled, adopted or synced again for it."""
        if intent.state != IntentState.UNRESOLVED or found_open or found_done or not found_fills:
            return False
        if sum(f.quantity for f in found_fills if f.order_ref == intent.order_ref) \
                >= intent.quantity:
            return False  # its own fills cover it: adopted FILLED
        last = next((e for e in reversed(self.store.journal(intent.order_ref))
                     if e.event == "ADOPTED_FROM_BROKER"), None)
        return (last is not None and not last.detail.get("open_orders")
                and not last.detail.get("completed_orders")
                and sorted(last.detail.get("executions") or [])
                == sorted(f.exec_id for f in found_fills))

    def _exit_marks_of(self, intent: Intent) -> _ExitMarks:
        return self._refresh_exit_marks().get(intent.order_ref) or _ExitMarks(intent.idea_id)

    def _original_cancelled_before_resend(self, intent: Intent, checked: list[str],
                                          now: datetime) -> None:
        """Rule R (DECIDED 61, decision 1; default exit mode): a submitted exit of unknown outcome
        that no-trace lookups found nowhere is NEVER sent again under its own ref. The bot still
        asks the broker to cancel it (RESEND_CANCEL_REQUESTED, journaled before the request), since
        that is what turns a hidden live original into a visible ended one, and reads open
        orders, executions and completed orders again (RESEND_CANCEL_RESULT):

        * the broker shows the order now (the cancel ended a hidden original, or a late fill or
          row appeared): FOUND, it is adopted (``_resolve``); if it ended unfilled, its late
          replacement is decided by ``_evaluate_replacements`` under a NEW ref;
        * the broker answers "not found" and shows nothing: NOT_FOUND, held back exactly like an
          unconfirmed cancel ("not found" is no proof that the order ended: a broker can hide a
          live order and deny it);
        * anything else (the request failed or was not acknowledged, accepted with no trace, the
          broker unreadable): UNCONFIRMED, held back.

        Held back: UNKNOWN_OUTCOME_EXIT_NOT_RESENT opens once; the cancel is asked again after a
        new run of no-trace lookups, at most RESEND_CANCEL_ATTEMPTS times in all (counted from
        the journal, so a crash after a request does not earn a fourth), then EXIT_NOT_RESENT is
        journaled once and the intent is only looked up from then on (adopted if the broker ever
        shows it). An exit seen working after its end is held back for good on "not found"."""
        ref, idea = intent.order_ref, intent.idea_id
        m = self._exit_marks_of(intent)
        revived = m.revived > 0
        attempt = m.resend_cancels + 1
        if m.resend_cancels >= RESEND_CANCEL_ATTEMPTS:
            # The bound holds across a crash between a request and its result too (the request
            # row is journaled first): nothing more is asked, held back for good.
            self._hold_exit_back(intent, checked, revived, "CANCEL_NOT_CONFIRMED", m.resend_cancels)
            return
        self.store.log(now, RESEND_CANCEL_REQUESTED, order_ref=ref, idea_id=idea, attempt=attempt,
                       revived=revived, rule="rule R: the original is asked to be cancelled so "
                       "that a hidden live order becomes a visible ended one; nothing is ever "
                       "sent again under this ref")
        answer = "accepted"
        try:
            self.broker.cancel(ref)
        except OrderNotFound:
            answer = "not found"
        except AckLost as exc:
            answer = f"acknowledgement lost: {exc}"
        except BrokerError as exc:
            answer = f"failed: {exc}"
        refs = set(checked)
        trace: dict | None = None
        read_error: BrokerError | None = None
        for k in range(self.config.confirm_attempts):
            if k and self.config.confirm_wait_seconds:
                time.sleep(self.config.confirm_wait_seconds)
            try:
                open_orders = self.broker.open_orders()
                fills = self.broker.executions()
                completed = self.broker.completed_orders(
                    since=intent.created_at - COMPLETED_LOOKBACK)
            except BrokerError as exc:
                read_error = exc
                continue
            read_error = None
            found = {"open_orders": [o.order_ref for o in open_orders if o.order_ref in refs],
                     "executions": [f.exec_id for f in fills if f.order_ref in refs],
                     "completed_orders": {o.order_ref: o.status.value for o in completed
                                          if o.order_ref in refs}}
            if any(found.values()):
                trace = found
                break
        if trace is not None:
            self.store.log(self.clock(), RESEND_CANCEL_RESULT, order_ref=ref, idea_id=idea,
                           result="FOUND", answer=answer, attempt=attempt, **trace,
                           rule="the broker shows the order after the cancel: adopted, never "
                           "sent again under this ref")
            self._resolve(self.store.intent(ref))
            after = self.store.intent(ref)
            # A revived exit: this cancel is the proof review S1 asks for once the order is
            # unlisted and terminal; its end is recorded as a confirmed cancel (its own record,
            # EXIT_CANCELLED_TO_CONFIRM_END). Otherwise the S1 watch goes on.
            if ref in self._revived_refs and after.state in (
                    IntentState.CANCELLED, IntentState.REJECTED, IntentState.FILLED) \
                    and not trace["open_orders"] and trace["completed_orders"]:
                self._ended_reads.pop(ref, None)
                self._end_confirmed_by_cancel(after, self._exit_marks_of(after), self.clock())
            return
        if answer == "not found" and read_error is None:
            self.store.log(self.clock(), RESEND_CANCEL_RESULT, order_ref=ref, idea_id=idea,
                           result="NOT_FOUND", answer=answer, attempt=attempt,
                           rule="rule R: 'not found' is no proof that the order ended (a broker "
                           "can hide a live order and deny it): held back like an unconfirmed "
                           "cancel, nothing is sent")
            why = "REVIVED" if revived else (
                "CANCEL_NOT_CONFIRMED" if attempt >= RESEND_CANCEL_ATTEMPTS else None)
        else:
            self.store.log(self.clock(), RESEND_CANCEL_RESULT, order_ref=ref, idea_id=idea,
                           result="UNCONFIRMED", answer=answer, attempt=attempt,
                           read_error=str(read_error) if read_error is not None else None,
                           rule="the cancel is not confirmed: nothing is sent")
            if read_error is not None:
                self._broker_unreadable("lookup", read_error)
            why = "CANCEL_NOT_CONFIRMED" if attempt >= RESEND_CANCEL_ATTEMPTS else None
        self._hold_exit_back(intent, checked, revived, why, attempt)

    def _hold_exit_back(self, intent: Intent, checked: list[str], revived: bool, why: str | None,
                        attempts: int) -> None:
        """Rule R: the exit of unknown outcome is not sent again (never, under its ref). ``why``
        set: the cancel is not asked again either (EXIT_NOT_RESENT, journaled once), looked up
        only. Its record (UNKNOWN_OUTCOME_EXIT_NOT_RESENT) opens once and its text follows the
        order's state (``_tell_unknown_exit``)."""
        ref, idea = intent.order_ref, intent.idea_id
        if why is not None and EXIT_NOT_RESENT not in self._exit_marks_of(intent).events:
            self.store.log(self.clock(), EXIT_NOT_RESENT, order_ref=ref, idea_id=idea, why=why,
                           attempts=attempts, rule="rule R: never sent again under this ref, the "
                           "cancel not asked again; looked up from now on")
        self._tell_unknown_exit(intent, checked=checked, revived=revived)

    def _tell_unknown_exit(self, intent: Intent, *, checked: list[str] | None = None,
                           revived: bool = False, open_new: bool = True) -> None:
        """The record of an exit of unknown outcome held back under rule R. Opened once (its
        UNKNOWN_OUTCOME_EXIT_NOT_RESENT row journaled then); while open its text follows the
        order's state, one UNKNOWN_EXIT_TEXT_CHANGED row per change. ``open_new`` False: only an
        open record's text is brought up to date."""
        ref, idea = intent.order_ref, intent.idea_id
        detail = self._unknown_exit_text(intent)
        now = self.clock()
        if open_new and self.store.raise_exception(now, UNKNOWN_OUTCOME_EXIT_NOT_RESENT, detail,
                                                   idea_id=idea, order_ref=ref):
            self.store.log(now, UNKNOWN_OUTCOME_EXIT_NOT_RESENT, order_ref=ref, idea_id=idea,
                           checked=checked or [ref], revived=revived,
                           rule="rule R: an exit of unknown outcome is never sent again under "
                           "its ref")
        elif self.store.update_exception_detail(UNKNOWN_OUTCOME_EXIT_NOT_RESENT, detail,
                                                idea_id=idea, order_ref=ref):
            self.store.log(now, UNKNOWN_EXIT_TEXT_CHANGED, order_ref=ref, idea_id=idea,
                           rule="the record's text follows the order's state")

    def _unknown_exit_text(self, intent: Intent) -> str:
        """The text of UNKNOWN_OUTCOME_EXIT_NOT_RESENT (the round-5 interface's wording: held; may
        still be sold or bought by the unresolved order; the release by its phrase). Flat: the
        separate risk of DECIDED 62, point 3 (the order may still execute beside a flat idea)."""
        ref, idea = intent.order_ref, intent.idea_id
        m = self._exit_marks_of(intent)
        pos = self.store.position(idea)
        held = pos.quantity if pos is not None else 0
        symbol = pos.symbol if pos is not None else intent.symbol
        filled = self.store.filled_quantity(ref)
        unfilled = max(intent.quantity - filled, 0)
        verb = "sold" if intent.side == OrderSide.SELL.value else "bought"
        sent = intent.submitted_at.isoformat() if intent.submitted_at else "at an unknown time"
        what = f"{intent.action.value} {intent.quantity} ({ref}), {unfilled} unfilled, sent {sent}"
        what += (f": its executions show {filled} of {intent.quantity}, its order row is not "
                 "shown" if filled else ": its acknowledgement was lost and the broker shows no "
                 "trace of it")
        if m.not_resent_why == "RESEND_BUDGET_EXHAUSTED":
            what += f" (it was sent {intent.attempts} times before rule R)"
        if m.revived:
            what += (" (it had been seen working after its end: the broker has contradicted "
                     "itself about this order)")
        if m.resend_cancels:
            what += (f". The bot asked the broker to cancel it {m.resend_cancels} time(s) (last "
                     f"answer: {m.cancel_answer or 'none recorded'}); "
                     + ("it asks no more" if EXIT_NOT_RESENT in m.events else
                        f"it asks again after each new run of {self.config.exit_no_trace_lookups} "
                        f"no-trace lookups over {self.config.settle_seconds:g} s, at most "
                        f"{RESEND_CANCEL_ATTEMPTS} times in all"))
        rule = (". Rule R: it is never sent again under this reference ('not found', elapsed time "
                "and an unchanged position do not prove that it ended); it counts as working for "
                f"its {unfilled}: no stop of the bot's is sized beside it, and a later publisher "
                "exit that with it could exceed what is held is refused. ")
        release = release_phrase(ref)
        tail = ("New exposure in this instrument is blocked. Resolves when the broker shows the "
                "order (adopted), on that release, or when you settle it.")
        if filled:
            # Case D: the broker shows executions of it, so it reached the broker and the release
            # (which attests it absent) is refused; nor can it be settled while its fills show.
            # Only the broker's own row of the order (cancelled or filled) resolves it.
            release_does = (f"The release ({release}) does not apply to it: the broker shows "
                            f"{filled} of it executed, so it reached the broker. ")
            tail = ("New exposure in this instrument is blocked. Resolves when the broker shows "
                    "the order's own row (adopted), which a cancel at the broker brings.")
        if held <= 0:
            if filled:
                return (f"The idea {idea} is flat; the order {ref} for {unfilled} may still "
                        f"execute; if it does the account is short by up to {unfilled}. Check it "
                        "at the broker for every client and cancel it if found. " + release_does
                        + what + rule + tail)
            return (f"The idea {idea} is flat; the order {ref} for {unfilled} may still execute; "
                    f"if it does the account is short by up to {unfilled}. Check it at the "
                    f"broker for every client, cancel it if found, then {release}. "
                    + what + rule + tail)
        may = min(unfilled, held)
        after_end = ("it is itself the one replacement of its publisher exit: no further order "
                     "is sent for that exit" if ref.endswith(REPLACEMENT_SUFFIX) else
                     "the bot places its stop and sends the publisher's exit once more under "
                     f"{replacement_ref(ref)} if that exit still applies")
        return (f"{may} of {held} {symbol} held by {idea} may still be {verb} by the unresolved "
                f"order {ref}; a sale by hand while it may still work can leave the account short "
                f"by up to {may}. Action: find it at the broker for every client (completed "
                "orders included) and cancel it there if it works: once the broker shows it "
                f"ended, {after_end}. "
                + (release_does if filled else
                   f"If no client has it and the position is intact: {release}. ")
                + "If you sell by hand, cancel it first, then attribute your execution: "
                f"{attribute_hint(idea)}. " + what + rule
                + "Shares without a working stop have their own alert (HELD_WITHOUT_WORKING_STOP). "
                + tail)

    def _unknown_exits(self, *, idea_id: str | None = None, like: Intent | None = None,
                       exclude: set[str] | frozenset[str] = frozenset()
                       ) -> dict[str, tuple[int, str, bool]]:
        """Rule R (default mode): the exits of unknown outcome after a submission (recorded or
        unresolved, sent at least once), each as (last known unfilled quantity, why, True: the
        store already counts it as committed). ``idea_id``: that idea's; ``like``: those on
        ``like``'s contract and side. Used to refuse a later exit beside them with the owner's
        alert (decision 5), never to count them twice. Empty in the bounded mode."""
        if self.config.exit_validity_seconds is not None:
            return {}
        out: dict[str, tuple[int, str, bool]] = {}
        for i in self.store.intents(UNRESOLVED_STATES):
            if i.action not in (Action.REDUCE, Action.CLOSE) or i.attempts <= 0 \
                    or i.order_ref in exclude:
                continue
            if idea_id is not None and i.idea_id != idea_id:
                continue
            if like is not None and (i.side != like.side or (i.contract_key or i.symbol)
                                     != (like.contract_key or like.symbol)):
                continue
            left = max(i.quantity - self.store.filled_quantity(i.order_ref), 0)
            if left:
                out[i.order_ref] = (
                    left, "its outcome is unknown: never sent again under its ref", True)
        return out

    # ------------------------------------------------------------------ rule R: the replacement

    def _evaluate_replacements(self, open_orders: list[BrokerOrder],
                               completed: list[BrokerOrder], positions_read: list) -> None:
        """Rule R, decision 2 (default mode; every normal sync, after protection, from this sync's
        reads). An exit held back under rule R (the bot asked its cancel before a resend and sent
        nothing since; not a revived one) that has ended unfilled or part filled (cancelled or
        rejected) gets ONE replacement under ``replacement_ref`` when, in this order:

        1. the publisher's exit still applies: not ALREADY_REPLACED (the ended order is itself
           the replacement), not SUPERSEDED (a later publisher exit of the idea was submitted
           since: an order went to the broker under its ref, whatever followed; the owner's
           DECIDED 66: a later exit refused, halted or never sent does not supersede, so the
           held-back exit keeps its one replacement; while a later exit is recorded and not sent
           yet, the question waits for it), not taken over by the operator (an
           applied settlement, release or
           attribution since the exit was recorded: OPERATOR_SATISFIED when it completed the
           exit, OPERATOR_TOOK_OVER otherwise; DECIDED 62, point 2), not IDEA_FLAT. Otherwise
           EXIT_REPLACEMENT_NOT_SENT says why, once, for good;
        2. the broker's own records prove its end: no order under its ref listed working and a
           terminal row for every order sent under it (counted by broker order id);
        3. the broker's position in the contract equals the ledger's, corroborated over the
           reconciliation window; no order that is not the bot's works on the exit side; and no
           other exit of the idea could, with the replacement, exceed what the idea holds.

        A replacement proven due is sent by ``recover`` right after this sync
        (``_send_due_replacements``). While 2 or 3 is missing for any reason other than the
        window still filling, EXIT_FOUND_BEFORE_RESEND says what is missing (once; its text
        follows the missing condition, one EXIT_REPLACEMENT_WAITING row per change). Costs
        nothing while no exit was held back under rule R."""
        marks = self._refresh_exit_marks()
        cands = {r for r, m in marks.items() if m.unsent_since_cancel and not m.revived
                 and not m.not_sent} - self._replacement_closed
        if not cands:
            return
        for intent in self.store.intents_for(cands):
            ref = intent.order_ref
            if intent.action not in (Action.REDUCE, Action.CLOSE) \
                    or intent.state == IntentState.FILLED:
                self._replacement_closed.add(ref)
                continue
            if marks[ref].replacement:
                self._replacement_outcome(intent)
                continue
            if intent.state not in (IntentState.CANCELLED, IntentState.REJECTED):
                continue  # it may still work: rule R holds it, nothing is decided yet
            pos = self.store.position(intent.idea_id)
            reported = max((o.filled_quantity for o in completed if o.order_ref == ref),
                           default=0)
            unfilled = intent.quantity - max(self.store.filled_quantity(ref), reported)
            if unfilled <= 0:
                self._replacement_closed.add(ref)
                continue
            why = self._replacement_not_applicable(intent, pos)
            if why is not None:
                self._replacement_not_sent(intent, why)
                continue
            if any(i.state in UNRESOLVED_STATES and i.attempts == 0
                   for i in self._later_exits(intent)):
                # DECIDED 66: a later publisher exit of the idea is recorded and not sent yet
                # (inside its own netting, or across a crash until the next cycle's lookup): it
                # supersedes this exit once it is sent, and leaves it its replacement if it ends
                # unsent. Decided then, quietly (it counts as committed meanwhile anyway).
                continue
            missing = self._replacement_unproven(intent, pos, min(unfilled, pos.quantity),
                                                 open_orders, completed, positions_read)
            if missing is None:
                if not self.halted():
                    self._due_replacements.append((ref, min(unfilled, pos.quantity)))
            elif missing[0] != "window":
                self._replacement_waits(intent, unfilled, missing)

    def _replacement_not_applicable(self, intent: Intent, pos: LedgerPosition | None
                                    ) -> str | None:
        """Why the publisher's exit ``intent`` no longer gets a replacement (None: it does)."""
        ref = intent.order_ref
        if ref.endswith(REPLACEMENT_SUFFIX):
            return ALREADY_REPLACED
        # The owner's DECIDED 66: only a later exit actually submitted for the idea (its attempt
        # counted: an order went to the broker under its ref, whatever happened to it since)
        # supersedes; one refused, halted or never sent leaves this exit its one replacement.
        if any(i.attempts > 0 for i in self._later_exits(intent)):
            return SUPERSEDED
        took = self._operator_took_over(intent, pos)
        if took is not None:
            return took
        if pos is None or pos.quantity <= 0:
            return IDEA_FLAT
        return None

    def _later_exits(self, intent: Intent) -> list[Intent]:
        """The publisher's exits (REDUCE / CLOSE, not a replacement) of ``intent``'s idea
        recorded after it, in the store's order, whatever their state."""
        out: list[Intent] = []
        later = False
        for i in self.store.intents():
            if i.order_ref == intent.order_ref:
                later = True
            elif later and i.idea_id == intent.idea_id \
                    and i.action in (Action.REDUCE, Action.CLOSE) \
                    and not i.order_ref.endswith(REPLACEMENT_SUFFIX):
                out.append(i)
        return out

    def _operator_took_over(self, intent: Intent, pos: LedgerPosition | None) -> str | None:
        """DECIDED 62, point 2: an applied settlement or release of this exit (or of its
        replacement), or an applied attribution of executions to its idea, since the exit was
        recorded, takes the exit over for good. OPERATOR_SATISFIED when the operator completed
        it (a FILLED settlement, attributed executions covering its unfilled quantity, or the
        idea flat after an attribution); OPERATOR_TOOK_OVER otherwise; None when neither."""
        refs = {intent.order_ref, replacement_ref(intent.order_ref)}
        first = next(iter(self.store.journal(intent.order_ref)), None)
        since = first.seq - 1 if first is not None else 0
        applied = [
            e for e in self.store.journal_since(since, TAKEOVER_EVENTS)
            if (e.order_ref in refs or (e.event == OPERATOR_EXECUTION_ATTRIBUTED
                                        and e.idea_id == intent.idea_id))
            and e.detail.get("status") == "APPLIED"  # a REFUSED row is no takeover
        ]
        if not applied:
            return None
        filled = any(e.event in ("OPERATOR_SETTLEMENT", "OPERATOR_SETTLEMENT_CORRECTED")
                     and e.detail.get("outcome") == "FILLED" for e in applied)
        attributed = sum(int(e.detail.get("quantity") or 0) for e in applied
                         if e.event == OPERATOR_EXECUTION_ATTRIBUTED)
        unfilled = max(intent.quantity - self.store.filled_quantity(intent.order_ref), 0)
        flat = pos is None or pos.quantity <= 0
        if filled or (attributed and (attributed >= unfilled or flat)):
            return OPERATOR_SATISFIED
        return OPERATOR_TOOK_OVER

    def _replacement_unproven(self, intent: Intent, pos: LedgerPosition, quantity: int,
                              open_orders: list[BrokerOrder], completed: list[BrokerOrder],
                              positions_read: list) -> tuple[str, str] | None:
        """What is not established yet for the replacement of ``intent`` (condition, text), from
        one sync's reads, or None when everything is."""
        ref = intent.order_ref
        if any(o.order_ref == ref for o in open_orders):
            return ("listed", f"an order under {ref} is listed working")
        terminal = {o.broker_order_id for o in completed if o.order_ref == ref
                    and o.status in TERMINAL_STATUSES}
        sent = max(intent.attempts, 1)
        if len(terminal) < sent:
            return ("terminal", (f"the broker shows a terminal record of {len(terminal)} of the "
                                 f"{sent} order(s) sent under {ref}"))
        key = self._key_of(pos.symbol, pos.asset_class, pos.contract_key)
        exit_side = OrderSide.SELL if pos.position_side == PositionSide.LONG else OrderSide.BUY
        foreign = sorted(o.order_ref for o in open_orders if o.contract.contract_key == key
                         and o.side == exit_side and self.store.order(o.order_ref) is None)
        if foreign:
            return ("foreign", (f"orders that are not the bot's work on the exit side of the "
                                f"contract ({', '.join(foreign)})"))
        held = sum(p.quantity for p in positions_read if p.contract.contract_key == key)
        ledger = self._ledger_net(key)
        if held != ledger:
            return ("differs", (f"the broker's position in the contract ({held}) differs from "
                                f"the ledger's ({ledger})"))
        if self._corroborated(self._held_runs.get(key), held) is None:
            return ("window", "the position is being confirmed over the reconciliation window")
        others = self.store.committed_exit_quantity(pos.idea_id) + sum(
            q for q, _, counted in self._maybe_live_exits(idea_id=pos.idea_id).values()
            if not counted)
        if others + quantity > pos.quantity:
            return ("exceeds", (f"other exits of the idea ({others}) with the replacement "
                                f"({quantity}) could exceed the {pos.quantity} held"))
        return None

    def _ledger_net(self, key: str) -> int:
        """The ledger's signed position in a contract, every idea in it together."""
        return sum((1 if p.position_side == PositionSide.LONG else -1) * p.quantity
                   for p in self.store.positions()
                   if p.quantity > 0 and self._key_of(p.symbol, p.asset_class,
                                                      p.contract_key) == key)

    def _replacement_waits(self, intent: Intent, unfilled: int, missing: tuple[str, str]) -> None:
        """The held-back exit has ended but its replacement is not proven safe yet for a reason
        that may last (not the window still filling): EXIT_FOUND_BEFORE_RESEND says so (raised
        once, its text following the missing condition)."""
        ref, idea = intent.order_ref, intent.idea_id
        now = self.clock()
        detail = (
            f"{intent.action.value} {intent.quantity} ({ref}) had an unknown outcome and was held "
            "back under rule R; the broker then showed it ended "
            f"({intent.state.value}, {intent.quantity - unfilled} of {intent.quantity} "
            "executed). It is never sent again under its ref. The publisher's exit is sent once "
            f"more, under {replacement_ref(ref)} for at most {unfilled}, only once the broker's "
            "records prove the order ended, the position is confirmed, no order that is not the "
            f"bot's works on the exit side and nothing else could exceed what is held. Missing "
            f"now: {missing[1]}. Until then nothing is sent for it; the idea's stop is placed "
            "for what is held. If you exit by hand instead, attribute your execution "
            f"({attribute_hint(idea)}): the bot then sends nothing. Acknowledge once read; "
            "resolves on its own when the replacement is sent or decided against, or when the "
            "idea is flat.")
        if self.store.raise_exception(now, EXIT_FOUND_BEFORE_RESEND, detail, idea_id=idea,
                                      order_ref=ref):
            self.store.log(now, EXIT_FOUND_BEFORE_RESEND, order_ref=ref, idea_id=idea,
                           state=intent.state.value, filled=intent.quantity - unfilled,
                           missing=missing[0],
                           rule="rule R: the held-back exit ended; its replacement waits for "
                           "the broker's evidence")
        elif self.store.update_exception_detail(EXIT_FOUND_BEFORE_RESEND, detail, idea_id=idea,
                                                order_ref=ref):
            self.store.log(now, EXIT_REPLACEMENT_WAITING, order_ref=ref, idea_id=idea,
                           missing=missing[0])

    def _replacement_not_sent(self, intent: Intent, why: str) -> None:
        """EXIT_REPLACEMENT_NOT_SENT for ``intent`` (the ended publisher exit, or the ended
        replacement for ALREADY_REPLACED): a record to acknowledge, raised first, then its row,
        once; the waiting record resolves. Protection is reconciled by the normal upkeep, as for
        any exit that ended."""
        ref, idea = intent.order_ref, intent.idea_id
        if self._exit_marks_of(intent).not_sent:
            self._replacement_closed.add(ref)
            return  # said once (a nested sync may have said it already)
        pos = self.store.position(idea)
        held = pos.quantity if pos is not None else 0
        now = self.clock()
        sent = ", ".join(i.order_ref for i in self._later_exits(intent)
                         if i.attempts > 0) if why == SUPERSEDED else ""
        reasons = {
            SUPERSEDED: (f"a later publisher exit of this idea was sent since ({sent}): that exit "
                         "decides"),
            IDEA_FLAT: "the idea is flat",
            OPERATOR_SATISFIED: "you completed this exit yourself (a FILLED settlement or your "
                                "attributed executions)",
            OPERATOR_TOOK_OVER: "you took this exit over (an applied settlement, release or "
                                "attribution): it is never replaced automatically",
            ALREADY_REPLACED: "this order is itself the one replacement of its publisher exit: "
                              "no third order is sent",
        }
        said = reasons.get(why, f"the replacement was refused ({why})")
        detail = (f"{intent.action.value} {intent.quantity} ({ref}) of {idea} ended "
                  f"({intent.state.value}) after its acknowledgement was lost, and no "
                  f"replacement is sent: {said}. {held} held by the idea; the bot's stop is "
                  "placed or sized for what is held, as after any exit that ended.")
        if why not in (SUPERSEDED, IDEA_FLAT, OPERATOR_SATISFIED, OPERATOR_TOOK_OVER):
            detail += (" The publisher's exit is not carried out for what is still held: exit by "
                       "hand if it should be, then attribute your execution "
                       f"({attribute_hint(idea)}).")
        detail += " Acknowledge once read."
        self.store.raise_exception(now, EXIT_REPLACEMENT_NOT_SENT, detail, idea_id=idea,
                                   order_ref=ref)
        self.store.log(now, EXIT_REPLACEMENT_NOT_SENT, order_ref=ref, idea_id=idea, why=why,
                       state=intent.state.value, held=held,
                       rule="rule R: no replacement is sent for this exit")
        self.store.resolve_exceptions(now, EXIT_FOUND_BEFORE_RESEND, idea_id=idea, order_ref=ref)
        self._replacement_closed.add(ref)

    def _replacement_outcome(self, intent: Intent) -> None:
        """After EXIT_REPLACEMENT_RECORDED for ``intent``: a replacement refused before it was
        sent (netting, pricing, account check, the halt) or ended without ever being submitted
        (taken over by the operator) is told once (EXIT_REPLACEMENT_NOT_SENT); one that was
        submitted closes the question (whatever it does next, rule R governs it)."""
        ref = intent.order_ref
        r = self.store.intent(replacement_ref(ref))
        if r is None:
            self._replacement_closed.add(ref)
            return
        if r.attempts == 0 and r.state in UNRESOLVED_STATES:
            return  # recorded, not yet submitted: ``recover`` sends it or withdraws it
        if r.attempts == 0:
            pos = self.store.position(intent.idea_id)
            took = self._operator_took_over(intent, pos)
            code = took or ":".join(x for x in r.reasons[:2]
                                    if x != EXIT_REPLACEMENT_NOT_SENT) or r.state.value
            self._replacement_not_sent(intent, code)
            return
        self.store.resolve_exceptions(self.clock(), EXIT_FOUND_BEFORE_RESEND,
                                      idea_id=intent.idea_id, order_ref=ref)
        self._replacement_closed.add(ref)

    def _send_due_replacements(self) -> None:
        """Rule R, decision 2: write ahead and send each replacement the last sync proved due.
        One transaction holds the new intent (RECORDED, under ``replacement_ref``, at a limit
        priced from a fresh quote), its order row, INTENT_RECORDED and EXIT_REPLACEMENT_RECORDED;
        only then is it submitted, through the normal netting and account check. A ref that
        already exists is never recorded again, so a crash at any point between the proof and
        the acknowledgement sends it at most once (recorded, never submitted: ``recover`` sends
        it once, after checking again that the exit still applies; submitted: rule R)."""
        due, self._due_replacements = self._due_replacements, []
        for ref, quantity in due:
            orig = self.store.intent(ref)
            rref = replacement_ref(ref)
            if orig is None or self.store.intent(rref) is not None \
                    or orig.state not in (IntentState.CANCELLED, IntentState.REJECTED) \
                    or orig.side is None:
                continue
            pos = self.store.position(orig.idea_id)
            if pos is None or pos.quantity <= 0:
                continue
            quantity = min(quantity, pos.quantity)
            contract, _ = self._contract_for(orig)
            if contract is None:
                continue
            side = OrderSide(orig.side)
            now = self.clock()
            limit, problem = self._exit_limit(contract, side, now)
            limit_text = str(limit) if limit is not None else orig.limit_price
            intent = orig.model_copy(update={
                "order_ref": rref, "action_id": f"{orig.action_id}{REPLACEMENT_SUFFIX}",
                "quantity": quantity, "limit_price": limit_text,
                "state": IntentState.REFUSED if problem else IntentState.RECORDED,
                "broker_status": None, "attempts": 0,
                "reasons": [EXIT_WITHOUT_QUOTE, problem] if problem else [],
                "submitted_at": None, "created_at": now, "updated_at": now,
                "contract_key": contract.contract_key, "contract": contract.model_dump_json(),
            })
            with self.store.tx() as c:
                self.store.insert_intent(c, intent)
                self.store.insert_order(c, OrderRow(
                    order_ref=rref, intent_ref=rref, idea_id=orig.idea_id, role=Role.EXIT,
                    parent_ref=None, symbol=contract.symbol, contract_key=contract.contract_key,
                    side=side.value, quantity=quantity, order_type=OrderType.LMT.value,
                    limit_price=limit_text, status="NotSubmitted" if problem else "Recorded",
                    updated_at=now,
                ))
                self.store.log(now, "INTENT_RECORDED", order_ref=rref, idea_id=orig.idea_id,
                               c=c, action=orig.action.value, contract=contract.contract_key,
                               side=side.value, quantity=quantity, limit=limit_text,
                               gate=orig.gate_reasons, orders=[rref])
                self.store.log(now, EXIT_REPLACEMENT_RECORDED, order_ref=ref,
                               idea_id=orig.idea_id, c=c, replacement_ref=rref,
                               quantity=quantity, limit=limit_text, refused=problem,
                               rule="rule R: the one replacement of this publisher exit, under "
                               "its own deterministic ref, written ahead before anything is "
                               "submitted")
            if problem:
                self.store.raise_exception(
                    now, EXIT_WITHOUT_QUOTE,
                    f"{orig.action.value} {quantity} of {orig.idea_id}, the replacement {rref} "
                    f"of {ref}, not sent: {problem}; it is not sent later either (one "
                    "replacement per publisher exit). The protective stop, if any, remains the "
                    "protection.", idea_id=orig.idea_id, order_ref=rref)
                self._replacement_not_sent(orig, f"{EXIT_WITHOUT_QUOTE}:{problem}")
                continue
            order = OrderIntent(order_ref=rref, contract=contract, side=side, quantity=quantity,
                                order_type=OrderType.LMT, limit_price=limit, reduce_only=True)
            self._submit_exit(self.store.intent(rref), order)
            self._replacement_outcome(self.store.intent(ref))

    def _replacement_withdrawn(self, intent: Intent) -> bool:
        """A replacement recorded but never submitted (a crash came between): before ``recover``
        sends it, the exit must still apply. When it no longer does (superseded, taken over by
        the operator, the idea flat), it is never submitted: it ends REFUSED and
        EXIT_REPLACEMENT_NOT_SENT says why. False in the bounded mode and for anything else."""
        if self.config.exit_validity_seconds is not None or intent.attempts != 0 \
                or intent.action not in (Action.REDUCE, Action.CLOSE) \
                or not intent.order_ref.endswith(REPLACEMENT_SUFFIX):
            return False
        orig = self.store.intent(intent.order_ref[: -len(REPLACEMENT_SUFFIX)])
        pos = self.store.position(intent.idea_id)
        why = self._replacement_not_applicable(orig, pos) if orig is not None \
            else "ORIGINAL_UNKNOWN"
        if why is None:
            return False
        now = self.clock()
        self.store.set_state(intent.order_ref, IntentState.REFUSED, now,
                             reasons=[EXIT_REPLACEMENT_NOT_SENT, why])
        for row in self.store.orders(intent.order_ref):
            self.store.update_order(row.order_ref, now, status="NotSubmitted")
        if orig is not None:
            self._replacement_not_sent(orig, why)
        self.sync()  # terminal now: a stop its netting cancelled comes back
        return True

    # ------------------------------------------------------------------ rule R: protection

    def _refresh_cut_stops(self) -> None:
        """The stops ``_maintain_protection`` cut for want of broker cover (PROTECTIVE_CANCELLED
        with CUT_STOP_REASON), read incrementally from the journal (rebuilt after a start)."""
        for e in self.store.journal_since(self._cut_seq, ("PROTECTIVE_CANCELLED",)):
            self._cut_seq = e.seq
            if e.order_ref and e.detail.get("reason") == CUT_STOP_REASON:
                self._cut_stops[e.order_ref] = e.idea_id or ""

    def _return_cut_stops(self, open_orders: list[BrokerOrder], completed: list[BrokerOrder],
                          positions_read: list) -> None:
        """Rule R, the reviewer's REDUCE case (default mode). When the broker holds less than
        the ledger less every exit that may still work, confirmed over the reconciliation
        window, the upkeep cuts the idea's stop: a hidden exit that filled and another seller
        beside a hidden exit that still works read the same, and in the second case the stop
        could sell what is not held. That stop is placed again once the evidence permits, from
        this sync's reads: no exit of the idea may still work (nothing committed, nothing of
        unknown or unproven outcome), the broker's position in the contract equals the
        ledger's and is corroborated over the window, every exit-side order is the bot's, no
        exit's fill is reported beyond what the ledger applied, and the old stop is cancelled at
        the broker. Then a stop for the smaller of what the idea holds and what the broker
        holds less its exit-side orders, written ahead, never resent (PROTECTIVE_STOP_RETURN_
        SUBMIT). This is also the hook a release uses: once the released exit no longer counts,
        the next normal sync places the stop."""
        self._refresh_cut_stops()
        if not self._cut_stops:
            return
        listed = {o.order_ref for o in open_orders}
        for pos in self.store.positions():
            ref = pos.stop_ref
            if not ref or ref not in self._cut_stops or ref in listed or pos.quantity <= 0 \
                    or pos.stop_price is None or pos.protection_series == "REFERENCE" \
                    or pos.backstop_ref:
                continue
            self._return_cut_stop(pos, open_orders, completed, positions_read)

    def _return_cut_stop(self, pos: LedgerPosition, open_orders: list[BrokerOrder],
                         completed: list[BrokerOrder], positions_read: list) -> None:
        idea = pos.idea_id
        old = [o for o in completed if o.order_ref == pos.stop_ref]
        if not old or any(o.status not in (OrderStatus.CANCELLED, OrderStatus.API_CANCELLED)
                          for o in old):
            return
        if self.store.committed_exit_quantity(idea) > 0 or self._maybe_live_exits(idea_id=idea):
            return
        key = self._key_of(pos.symbol, pos.asset_class, pos.contract_key)
        long = pos.position_side == PositionSide.LONG
        side = OrderSide.SELL if long else OrderSide.BUY
        held = sum(p.quantity for p in positions_read if p.contract.contract_key == key)
        if held != self._ledger_net(key) \
                or self._corroborated(self._held_runs.get(key), held) is None:
            return
        if any(o.contract.contract_key == key and o.side == side
               and self.store.order(o.order_ref) is None for o in open_orders):
            return  # an order that is not the bot's: protection stays with the operator
        rows = [*open_orders, *completed]
        for i in self.store.intents():
            if i.idea_id == idea and i.action in (Action.REDUCE, Action.CLOSE) and max(
                    (o.filled_quantity for o in rows if o.order_ref == i.order_ref),
                    default=0) > self.store.filled_quantity(i.order_ref):
                return  # an exit fill the ledger has not applied (review B1 (b))
        groups: dict[str, int] = {}
        for o in open_orders:
            if o.contract.contract_key == key and o.side == side:
                g = o.parent_ref or o.order_ref
                groups[g] = max(groups.get(g, 0), o.remaining)
        # Another idea's exit in the contract that may still sell (bought, for a short) without
        # being listed: of unknown outcome, recorded, or counted while its end is unproven. Its
        # unfilled quantity is room the stop may not take (two ideas share the broker's
        # position; never a stop that, with it, could sell what is not held).
        listed = {o.order_ref for o in open_orders}
        unlisted = sum(
            max(i.quantity - self.store.filled_quantity(i.order_ref), 0)
            for i in self.store.intents(UNRESOLVED_STATES | {IntentState.WORKING})
            if i.action in (Action.REDUCE, Action.CLOSE) and i.side == side.value
            and i.order_ref not in listed
            and (i.contract_key == key or (not i.contract_key and i.symbol == pos.symbol)))
        for p in self.store.positions():
            if p.idea_id != idea and self._key_of(p.symbol, p.asset_class,
                                                  p.contract_key) == key:
                unlisted += sum(q for r, (q, _, counted) in self._maybe_live_exits(
                    idea_id=p.idea_id).items() if not counted and r not in listed)
        cover = min(pos.quantity, (held if long else -held) - sum(groups.values()) - unlisted)
        old_row = self.store.order(pos.stop_ref)
        contract = _contract_from(pos.contract)
        if cover <= 0 or old_row is None or contract is None:
            return
        now = self.clock()
        n = sum(1 for r in self.store.orders() if r.idea_id == idea and r.role == Role.STOP) + 1
        new_ref = f"{old_row.intent_ref}.STP{n}"
        stop_price = Decimal(pos.stop_price)
        order = OrderIntent(order_ref=new_ref, contract=contract, side=side, quantity=cover,
                            order_type=OrderType.STP, stop_price=stop_price,
                            tif=self.config.protective_tif, reduce_only=True)
        with self.store.tx() as c:
            self.store.insert_order(c, OrderRow(
                order_ref=new_ref, intent_ref=old_row.intent_ref, idea_id=idea, role=Role.STOP,
                parent_ref=None, symbol=contract.symbol, contract_key=contract.contract_key,
                side=side.value, quantity=cover, order_type=OrderType.STP.value,
                stop_price=str(stop_price), status="Recorded", updated_at=now,
            ))
            self.store.set_stop_ref(c, idea, new_ref, now)
            self.store.log(now, PROTECTIVE_STOP_RETURN_SUBMIT, order_ref=pos.stop_ref,
                           idea_id=idea, c=c, stop_ref=new_ref, quantity=cover,
                           stop_price=str(stop_price), broker_held=held,
                           rule="rule R: the stop cut for want of broker cover comes back once "
                           "no exit may still work and the position is confirmed; once, never "
                           "resent")
        self._cut_stops.pop(pos.stop_ref, None)
        if pos.target_ref and not any(o.order_ref == pos.target_ref for o in open_orders):
            detail = (f"the stop of {idea} was cut while the broker held less than the ledger "
                      f"less its exits, and is placed again ({new_ref} for {cover}); its target "
                      f"{pos.target_ref} at {pos.target_price}, cut with it, is not placed "
                      "again (apart from the stop, outside their one-cancels-other bracket, the "
                      "two could sell more than is held). Resolves on its own when the idea is "
                      "flat.")
            if self.store.raise_exception(now, PROTECTIVE_TARGET_NOT_REPLACED, detail,
                                          idea_id=idea, order_ref=pos.stop_ref):
                self.store.log(now, PROTECTIVE_TARGET_NOT_REPLACED, order_ref=pos.stop_ref,
                               idea_id=idea, target_ref=pos.target_ref,
                               target_price=pos.target_price)
        try:
            acks = self.broker.submit(order, [])
        except AckLost as exc:
            self.store.log(self.clock(), "PROTECTIVE_STOP_REPLACE_ACK_LOST", order_ref=new_ref,
                           idea_id=idea, error=str(exc),
                           rule="never resent: adopted by its ref if it appears at the broker")
            return
        except BrokerError as exc:
            self.store.update_order(new_ref, self.clock(), status="NotSubmitted")
            self.store.log(self.clock(), "PROTECTIVE_STOP_REPLACE_FAILED", order_ref=new_ref,
                           idea_id=idea, error=str(exc), rule="definite failure: not retried")
            return
        for a in acks:
            self.store.update_order(a.order_ref, self.clock(), status=a.status.value,
                                    quantity=a.quantity)
        self.store.log(self.clock(), "PROTECTIVE_STOP_RETURNED", order_ref=pos.stop_ref,
                       idea_id=idea, stop_ref=new_ref,
                       statuses={a.order_ref: a.status.value for a in acks})

    def _without_stop_lead(self, pos: LedgerPosition, stop: int,
                           intents: list[Intent]) -> tuple[str, int, int]:
        """The text of the one alert for held shares without a working stop (DECIDED 62, point
        3), with its numbers (without a working stop, may still be sold or bought): the three
        quantities named as the round-5 interface names them; the exits that may still sell
        them, resting or unresolved, with their refs: this idea's, and in a contract ideas share
        every other idea's exit on the same side that may still sell (resting, of unknown
        outcome, recorded, or ended but not proven ended: ``_shared_contract_exits``), since it
        sells from the same position at the broker (DECIDED 61, point 3: shares without a stop
        are not shares safe to sell by hand while a possibly live exit may still consume them);
        what a hand sale risks; the release by its phrase where it applies (this idea's exits).

        Acceptance N-1 (the same rule for the bot's other working orders): in a contract ideas
        share, or whenever fewer shares could be sold by hand than are without a stop, the text
        also says how many the broker holds in the contract, how many of them the bot's working
        orders of every idea there may still sell (stops, targets and backstops,
        ``_protective_in_contract``, and the exits above), and so how many could be sold by hand
        without an order of the bot's selling them too. "No order of the bot's may still sell
        them" appears only when no exit is named and that number covers every share without a
        stop. When the broker holds less than the ledger of the contract's ideas, the text points
        to the attribution ("if you sold by hand"), not to another sale. The broker's position is
        the cycle's last read (``_held_runs``); unknown, nothing is claimed of it."""
        idea, held = pos.idea_id, pos.quantity
        without = max(held - stop, 0)
        long = pos.position_side == PositionSide.LONG
        verb = "sold" if long else "bought"
        act, acting = ("sell", "selling") if long else ("buy", "buying")
        parts: list[str] = []
        releasable: list[str] = []
        may = 0
        for i in intents:
            if i.idea_id != idea or i.action not in (Action.REDUCE, Action.CLOSE) \
                    or i.state not in UNRESOLVED_STATES | {IntentState.WORKING}:
                continue
            left = max(i.quantity - self.store.filled_quantity(i.order_ref), 0)
            if not left:
                continue
            label = self._exit_label(i)
            if i.state != IntentState.WORKING and i.attempts != 0 and self._release_applies(i):
                releasable.append(i.order_ref)
            parts.append(f"{i.order_ref} ({left} unfilled, {label})")
            may += left
        for ref, (q, why, counted) in sorted(self._maybe_live_exits(idea_id=idea).items()):
            if counted:
                continue
            parts.append(f"{ref} ({q} unfilled; {why})")
            may += q
            settled = self.store.intent(ref)
            if why.startswith("settled") and settled is not None \
                    and self._release_applies(settled):
                releasable.append(ref)
        others = self._shared_contract_exits(pos, intents)
        for ref, other, q, what in others:
            parts.append(f"{ref} ({q} unfilled, {what}; an exit of {other}, which shares this "
                         "contract)")
            may += q
        exits = may  # every exit named above, this idea's and the others', not capped
        may = min(may, held)
        key = self._key_of(pos.symbol, pos.asset_class, pos.contract_key)
        sign = 1 if long else -1
        run = self._held_runs.get(key)
        broker = max(sign * run[-1][1], 0) if run else None
        ledger = max(sign * self._ledger_net(key), 0)
        protective = self._protective_in_contract(pos, key)
        shared = bool(others) or any(i != idea for i in protective) or any(
            p.idea_id != idea and p.quantity > 0
            and self._key_of(p.symbol, p.asset_class, p.contract_key) == key
            for p in self.store.positions())
        bot = sum(protective.values()) + exits
        hand = max(broker - bot, 0) if broker is not None else None
        text = (f"{without} of {held} {pos.symbol} held by {idea} WITHOUT a working stop (the "
                f"bot's stop covers {stop}). ")
        if parts:
            text += (f"{may} may still be {verb} by: {'; '.join(parts)}. A resting or unresolved "
                     "exit commits shares but protects none of them, and a sale by hand beside "
                     f"it can leave the account short by up to {may}: cancel it at the broker "
                     "first. ")
            if others:
                text += ("An exit of another idea in this contract sells from the same position "
                         "at the broker: while it may still work, these shares are not safe to "
                         "sell by hand either. ")
            if releasable:
                text += ("Once you have checked that no client has it at the broker, with the "
                         "position intact, release it: " + ", ".join(release_phrase(r)
                                                                     for r in releasable) + ". ")
        if hand is not None and (shared or hand < without):
            orders = ", ".join(f"{i} {q}" for i, q in sorted(protective.items()))
            text += (f"In this contract the broker holds {broker} {pos.symbol}; the bot's working "
                     f"orders there, of every idea, may still {act} {bot} of them (stops and "
                     f"targets: {orders or 'none'}; exits: {exits}), so {hand} could be {verb} by "
                     f"hand without an order of the bot's {acting} them too")
            text += (". " if hand >= without else
                     f": {acting} more by hand can leave the account "
                     f"{'short' if long else 'long'}. ")
        if not parts and (hand >= without if hand is not None else not shared):
            text += "No order of the bot's may still sell them: protect or exit them by hand. "
        if broker is not None and broker < ledger:
            text += (f"The broker holds {broker} where the ledger of this contract's ideas holds "
                     f"{ledger}: if you sold by hand, attribute that sale by its execution id to "
                     f"the idea it was for ({attribute_hint('<idea>')}) rather than {acting} "
                     "again. ")
        text += (f"If you sell by hand, attribute it: {attribute_hint(idea)}. Resolves when the "
                 "bot's stop covers every share held, or when the idea is flat.")
        return text, without, may

    def _protective_in_contract(self, pos: LedgerPosition, key: str) -> dict[str, int]:
        """Acceptance N-1 (default mode, the alert's text only): per idea, what the bot's
        protective orders (stops, targets, backstops) in ``pos``'s contract, on its exit side,
        may still sell (buy, for a short); a bracket's stop and target (one cancels the other)
        count once. For an idea whose protection check ran, what that check left listed
        (``_protective_cover``: after its own resizes and cancels); for any other idea, its
        order rows as the last sync read them that may still work (listed, recorded or of
        unknown state)."""
        side = (OrderSide.SELL if pos.position_side == PositionSide.LONG else OrderSide.BUY).value
        live = {"Recorded", "Unknown"} | {st.value for st in WORKING_STATUSES}
        groups: dict[tuple[str, str], int] = {}
        ideas: set[str] = set()
        for r in self.store.orders():
            if r.role not in (Role.STOP, Role.TARGET, Role.BACKSTOP) or r.side != side:
                continue
            if not (r.contract_key == key or (not r.contract_key and r.symbol == pos.symbol)):
                continue
            ideas.add(r.idea_id)
            if r.status not in live or r.idea_id in self._protective_cover:
                continue
            g = (r.idea_id, r.parent_ref or r.order_ref)
            groups[g] = max(groups.get(g, 0), max(r.quantity - r.filled_quantity, 0))
        out: dict[str, int] = {}
        for (idea, _), q in groups.items():
            out[idea] = out.get(idea, 0) + q
        for idea in ideas & set(self._protective_cover):
            out[idea] = self._protective_cover[idea]
        return {i: q for i, q in out.items() if q}

    @staticmethod
    def _protective_listed(pos: LedgerPosition, listed: dict[str, BrokerOrder]) -> int:
        """What these listed protective orders of one idea may still sell (buy, for a short):
        on its exit side, a bracket's stop and target once (``_protective_in_contract``)."""
        side = OrderSide.SELL if pos.position_side == PositionSide.LONG else OrderSide.BUY
        groups: dict[str, int] = {}
        for o in listed.values():
            if o.side == side:
                g = o.parent_ref or o.order_ref
                groups[g] = max(groups.get(g, 0), o.remaining)
        return sum(groups.values())

    @staticmethod
    def _exit_label(i: Intent) -> str:
        """How the alert names the state of an exit that may still sell (or buy)."""
        if i.state == IntentState.WORKING:
            return "resting at the broker"
        if i.attempts == 0:
            return "recorded, not yet sent"
        return "outcome unknown: never sent again under its ref"

    def _shared_contract_exits(self, pos: LedgerPosition, intents: list[Intent]
                               ) -> list[tuple[str, str, int, str]]:
        """Review round 5, section 5 (default mode): the exits of OTHER ideas in ``pos``'s
        contract, on its exit side, that may still sell (buy, for a short) from the broker's
        position in the contract: resting, recorded or of unknown outcome (the store counts
        them), and those that ended but may still work (``_maybe_live_exits``: a cancel
        unconfirmed, a settlement not proven). Each as (ref, idea, unfilled, state), for the
        alert's text only: nothing is sized or sent from it."""
        key = self._key_of(pos.symbol, pos.asset_class, pos.contract_key)
        side = (OrderSide.SELL if pos.position_side == PositionSide.LONG else OrderSide.BUY).value

        def shared(i: Intent) -> bool:
            return i.idea_id != pos.idea_id and i.action in (Action.REDUCE, Action.CLOSE) \
                and i.side == side and (i.contract_key == key
                                        or (not i.contract_key and i.symbol == pos.symbol))

        out: list[tuple[str, str, int, str]] = []
        for i in intents:
            if not shared(i) or i.state not in UNRESOLVED_STATES | {IntentState.WORKING}:
                continue
            left = max(i.quantity - self.store.filled_quantity(i.order_ref), 0)
            if left:
                out.append((i.order_ref, i.idea_id, left, self._exit_label(i)))
        by_ref = {i.order_ref: i for i in intents}
        for ref, (q, why, counted) in sorted(self._maybe_live_exits().items()):
            i = by_ref.get(ref)
            if not counted and i is not None and shared(i):
                out.append((ref, i.idea_id, q, why))
        return out

    def _alert_without_stop(self) -> None:
        """DECIDED 62, point 3 (default mode), at the end of every completed reconciliation
        cycle (``recover``): for every idea holding shares, either the bot's own working stop (as
        the cycle's last protection check saw it, ``_stop_cover``) covers the whole held
        quantity and no HELD_WITHOUT_WORKING_STOP is open, or exactly one is. This is the only
        place that opens, updates or resolves that record, from this one computation, so a
        stop that a cycle places and then cancels again (or a switch of the protection check's
        verdict) never makes a second record for one stretch without a stop. Opened on the
        first cycle that finds the state, its text follows the quantities (one
        WITHOUT_STOP_TEXT_CHANGED row per change, no new record), resolved at the end of the
        first cycle whose check finds the stop covering what is held, or the idea flat.
        UNPROTECTED_POSITION is the protection check's own record and is not read here. A flat
        idea's exit that may still execute keeps its own blocking record open with the flat
        text (the separate risk)."""
        positions = self.store.positions()
        if not positions:
            return
        open_ = self.store.exceptions(open_only=True)
        intents = self.store.intents()
        unresolved_of: dict[str, list[Intent]] = {}
        for i in intents:
            if i.action in (Action.REDUCE, Action.CLOSE) and i.state in UNRESOLVED_STATES \
                    and i.attempts > 0 and i.quantity > self.store.filled_quantity(i.order_ref):
                unresolved_of.setdefault(i.idea_id, []).append(i)
        for pos in positions:
            idea = pos.idea_id
            mine = [e for e in open_ if e.idea_id == idea]
            held_rec = [e for e in mine if e.kind == HELD_WITHOUT_WORKING_STOP]
            now = self.clock()
            unresolved = unresolved_of.get(idea, [])
            if pos.quantity <= 0:
                if held_rec:
                    self.store.resolve_exceptions(now, HELD_WITHOUT_WORKING_STOP, idea_id=idea)
                for i in unresolved:  # flat, but an order of its exits may still execute
                    self._tell_unknown_exit(i)
                continue
            for i in unresolved:  # an open record's text follows the order's state
                self._tell_unknown_exit(i, open_new=False)
            stop = self._stop_cover.get(idea)
            if stop is None:
                continue  # not checked since the broker was last unreadable
            self._refused_beside_follows(pos, max(pos.quantity - stop, 0), open_)
            if stop >= pos.quantity:
                if held_rec:
                    self.store.resolve_exceptions(now, HELD_WITHOUT_WORKING_STOP, idea_id=idea)
                continue
            text, without, may = self._without_stop_lead(pos, stop, intents)
            if self.store.raise_exception(now, HELD_WITHOUT_WORKING_STOP, text, idea_id=idea):
                self.store.log(now, HELD_WITHOUT_WORKING_STOP, idea_id=idea, held=pos.quantity,
                               without=without, may=may,
                               rule="the one alert for held shares without a working stop: a "
                               "resting exit commits shares but is no stop cover")
            elif self.store.update_exception_detail(HELD_WITHOUT_WORKING_STOP, text,
                                                    idea_id=idea):
                self.store.log(now, WITHOUT_STOP_TEXT_CHANGED, idea_id=idea,
                               kind=HELD_WITHOUT_WORKING_STOP, held=pos.quantity,
                               without=without, may=may)

    def _refused_beside_follows(self, pos: LedgerPosition, without: int,
                                open_: list) -> None:
        """DECIDED 62, point 3 (one live number): an open EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT
        of the idea leads with the shares held WITHOUT a working stop (the owner's c20a alert).
        That count is the one the cycle's alert computes now (``without``), so the refused exit's
        record follows it (one WITHOUT_STOP_TEXT_CHANGED row per change, no new record)."""
        idea = pos.idea_id
        lead = f"{without} of {pos.quantity} {pos.symbol} held by {idea} WITHOUT a working stop. "
        for e in open_:
            if e.idea_id != idea or e.kind != EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT:
                continue
            _, sep, rest = e.detail.partition(" WITHOUT a working stop. ")
            if sep and self.store.update_exception_detail(
                    EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT, lead + rest, idea_id=idea,
                    order_ref=e.order_ref):
                self.store.log(self.clock(), WITHOUT_STOP_TEXT_CHANGED, order_ref=e.order_ref,
                               idea_id=idea, kind=EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT,
                               held=pos.quantity, without=without)

    def _resend_checks(self, intent: Intent, now: datetime) -> list[str]:
        """Everything an entry or add must pass at the moment of a resend, exactly as if it were
        new: source freshness, intent age, then the broker-quote sanity, collar and exposure caps
        of ``_entry_checks`` (the halt is checked in ``_submit``). Empty means it may be resent."""
        problems = []
        if intent.source_published_at is None or not source_is_fresh(
            intent.source_published_at, now, self.policy
        ):
            problems.append("SOURCE_NOT_FRESH")
        if (now - intent.created_at).total_seconds() > self.config.max_intent_age_seconds:
            problems.append("INTENT_TOO_OLD")
        if problems:
            return problems
        pos = self.store.position(intent.idea_id)
        if pos is None or intent.side is None:
            return ["IDEA_UNKNOWN"]
        contract, problem = self._contract_for(intent)
        if problem:
            return [problem]
        # Review S2: a never-submitted anchored entry is recovered under its own rule: the plan's
        # anchored limit, the per-side quote rule and the anchor's signal age.
        plan = _plan_of(intent.plan)
        fixed = _anchored_limit(plan)
        if fixed is not None:
            limit_age = plan.anchor_max_signal_age_seconds
            if not finite_positive(limit_age):
                return [ANCHOR_RULE_INCOMPLETE]
            if (now - intent.source_published_at).total_seconds() > limit_age:
                return [ANCHOR_SIGNAL_TOO_OLD]
        # An anchored entry is checked against its plan's execution reference, as at the first
        # attempt; every other entry exactly as before (its own entry reference).
        reference = (str(plan.execution_reference) if fixed is not None
                     and plan.execution_reference is not None else intent.entry_reference)
        limit, reasons = self._entry_checks(
            contract, OrderSide(intent.side), intent.quantity, reference,
            intent.idea_id, now, exclude_ref=intent.order_ref, fixed_limit=fixed,
            anchor_quote_age=_anchor_quote_age(plan),
            anchor_stop=_held_stop(plan, (plan.stop if plan is not None else None)
                                   if intent.action == Action.OPEN else _dec(pos.stop_price)),
            anchor_stop_distance=_stop_spec(plan),
            risk_stop=(_dec(intent.stop_price) if plan is None else plan.stop)
            if intent.action == Action.OPEN else _dec(pos.stop_price),
            risk_backstop=(plan.backstop_stop if plan else None)
            if intent.action == Action.OPEN else _dec(pos.backstop_price),
            risk_plan=plan, action=intent.action,
        )
        if reasons:
            return reasons
        if intent.limit_price is not None and _dec(intent.limit_price) != limit:
            return ["RESEND_LIMIT_WOULD_DIFFER"]
        return []

    def _reprice_exit(self, intent: Intent, now: datetime) -> bool:
        """An exit older than ``max_exit_intent_age_seconds`` is re-priced from a fresh quote
        exactly as a new exit would be. Without a usable quote it ends REFUSED with an open
        EXIT_WITHOUT_QUOTE exception; it is never sent at its old limit. True when re-priced."""
        pos = self.store.position(intent.idea_id)
        contract, problem = (None, "IDEA_UNKNOWN") if pos is None or intent.side is None else (
            self._contract_for(intent)
        )
        limit = None
        if problem is None:
            limit, problem = self._exit_limit(contract, OrderSide(intent.side), now)
        if problem:
            self.store.set_state(
                intent.order_ref, IntentState.REFUSED, now, reasons=[EXIT_WITHOUT_QUOTE, problem]
            )
            for row in self.store.orders(intent.order_ref):
                self.store.update_order(row.order_ref, now, status="NotSubmitted")
            detail = (
                f"{intent.action.value} {intent.quantity} of {intent.idea_id}, recorded "
                f"{intent.created_at.isoformat()}, not sent: {problem}; never sent at its old "
                "limit. The protective stop at the broker, if any, remains the protection."
            )
            self.store.raise_exception(
                now, EXIT_WITHOUT_QUOTE, detail, idea_id=intent.idea_id, order_ref=intent.order_ref
            )
            self.store.log(
                now, EXIT_WITHOUT_QUOTE, order_ref=intent.order_ref, idea_id=intent.idea_id,
                problem=problem, rule="stale exit and no usable quote: not sent",
            )
            self.sync()  # terminal now: protection is sized back to the position
            return False
        old = intent.limit_price
        self.store.set_intent_limit(intent.order_ref, str(limit), now)
        row = self.store.order(intent.order_ref)
        self.store.update_order(intent.order_ref, now, status=row.status, limit_price=str(limit))
        self.store.log(
            now, "EXIT_REPRICED", order_ref=intent.order_ref, idea_id=intent.idea_id,
            old_limit=old, new_limit=str(limit),
            rule="exit older than the maximum intent age: priced from a fresh quote",
        )
        return True

    def _submit_failed(self, intent: Intent, error: str) -> None:
        """A definite submit error is a known outcome: recorded, never resent."""
        now = self.clock()
        self.store.set_state(
            intent.order_ref, IntentState.REJECTED, now, broker_status="SubmitError",
            reasons=[SUBMIT_ERROR],
        )
        for row in self.store.orders(intent.order_ref):
            self.store.update_order(row.order_ref, now, status="NotSubmitted")
        if intent.action == Action.OPEN:
            pos = self.store.position(intent.idea_id)
            if pos is not None and pos.quantity == 0:
                self.store.update_position(intent.idea_id, now, status="NOT_FILLED")
        self.store.log(
            now,
            SUBMIT_ERROR,
            order_ref=intent.order_ref,
            idea_id=intent.idea_id,
            error=error,
            rule="definite submit error: outcome known, recorded, never resent",
        )
        if intent.action in (Action.REDUCE, Action.CLOSE):
            self.sync()  # terminal now: the stop cancelled for it is placed again (both modes)

    def _beyond_horizon(self, intent: Intent, checked: list[str], since: float) -> None:
        """Older than the broker's lookup history: absence cannot be proven. Never resent; it stays
        UNRESOLVED with an open exception for a human."""
        now = self.clock()
        detail = (
            f"submitted {since:.0f} s ago, beyond the {self.config.lookup_horizon_seconds} s "
            f"lookup horizon; no trace of {checked} proves nothing. Resolve at the broker by hand."
        )
        if self.store.raise_exception(
            now,
            UNKNOWN_OUTCOME_BEYOND_LOOKUP_HORIZON,
            detail,
            idea_id=intent.idea_id,
            order_ref=intent.order_ref,
        ):
            self.store.log(
                now,
                UNKNOWN_OUTCOME_BEYOND_LOOKUP_HORIZON,
                order_ref=intent.order_ref,
                idea_id=intent.idea_id,
                checked=checked,
                rule="outcome unknown beyond the lookup horizon: never resent",
            )

    def _expire(self, intent: Intent, checked: list[str], problems: list[str]) -> None:
        """No trace anywhere at the broker, and a resend would not pass the entry checks now: the
        entry is never sent. The intent ends REFUSED and an exception record makes it visible."""
        now = self.clock()
        self.store.set_state(
            intent.order_ref,
            IntentState.REFUSED,
            now,
            reasons=[STALE_AFTER_UNKNOWN_OUTCOME, *problems],
        )
        for row in self.store.orders(intent.order_ref):
            self.store.update_order(row.order_ref, now, status="NotSubmitted")
        if intent.action == Action.OPEN:
            pos = self.store.position(intent.idea_id)
            if pos is not None and pos.quantity == 0:
                self.store.update_position(intent.idea_id, now, status="NOT_FILLED")
        published = intent.source_published_at.isoformat() if intent.source_published_at else None
        detail = (
            f"no trace in open orders, executions or completed orders for {checked}; a resend "
            f"now fails {problems} (source published {published or 'at an unknown time'})"
        )
        self.store.raise_exception(
            now,
            STALE_AFTER_UNKNOWN_OUTCOME,
            detail,
            idea_id=intent.idea_id,
            order_ref=intent.order_ref,
        )
        self.store.log(
            now,
            STALE_AFTER_UNKNOWN_OUTCOME,
            order_ref=intent.order_ref,
            idea_id=intent.idea_id,
            checked=checked,
            problems=problems,
            source_published_at=published,
            rule="outcome unknown, no trace at the broker, resend checks fail: never resent",
        )

    def _adopt(self, intent: Intent, orders: list[BrokerOrder], fills) -> None:
        """Take the broker's view of the intent's orders as the truth, then apply fills."""
        now = self.clock()
        by_ref = {o.order_ref: o for o in orders}
        rows = self.store.orders(intent.order_ref)
        for row in rows:
            o = by_ref.get(row.order_ref)
            if o is not None:
                self.store.update_order(
                    row.order_ref, now, status=o.status.value, quantity=o.quantity
                )
        entry = by_ref.get(intent.order_ref)
        if entry is not None:
            state = _intent_state(entry.status, entry.filled_quantity, entry.quantity)
            broker_status = entry.status.value
            reasons = [entry.reason] if entry.reason else None
        else:
            # The entry's own row is not visible: only its own executions can settle it. A child
            # order's visibility or status proves nothing about the parent (IBKR brackets).
            filled = sum(f.quantity for f in fills if f.order_ref == intent.order_ref)
            if filled < intent.quantity:
                self._entry_state_unknown(
                    intent,
                    f"the entry's own row is in neither open nor completed orders and its "
                    f"executions show {filled} of {intent.quantity}",
                )
                self.sync()
                return
            state, broker_status, reasons = IntentState.FILLED, None, None
        if intent.action in (Action.OPEN, Action.ADD) and self.store.resolve_exceptions(
            now, ENTRY_STATE_UNKNOWN, idea_id=intent.idea_id, order_ref=intent.order_ref
        ):
            self.store.log(now, "ENTRY_STATE_SETTLED", order_ref=intent.order_ref,
                           idea_id=intent.idea_id, state=state.value)
        self.store.set_state(
            intent.order_ref, state, now, broker_status=broker_status, reasons=reasons
        )
        if state == IntentState.CANCELLED and intent.action == Action.OPEN:
            pos = self.store.position(intent.idea_id)
            if pos is not None and pos.quantity == 0 and not fills:
                self.store.update_position(intent.idea_id, now, status="NOT_FILLED")
        if state == IntentState.REJECTED:
            for row in rows:
                self.store.update_order(row.order_ref, now, status=OrderStatus.REJECTED.value)
            if intent.action == Action.OPEN:
                self.store.update_position(intent.idea_id, now, status="NOT_FILLED")
            self.store.log(
                now,
                "REJECTED",
                order_ref=intent.order_ref,
                idea_id=intent.idea_id,
                reason=entry.reason if entry else "",
            )
        self.sync()

    def _entry_state_unknown(self, intent: Intent, detail: str) -> None:
        """Never FILLED or CANCELLED on inference: the intent stays (or becomes) UNRESOLVED, is
        looked up again every cycle, and an ENTRY_STATE_UNKNOWN exception blocks new exposure in
        the instrument until the entry's own evidence settles it."""
        now = self.clock()
        self.store.set_state(intent.order_ref, IntentState.UNRESOLVED, now, broker_status="Unknown")
        if intent.action not in (Action.OPEN, Action.ADD):
            self.store.log(now, "EXIT_STATE_UNKNOWN", order_ref=intent.order_ref,
                           idea_id=intent.idea_id, detail=detail)
            return
        if self.store.raise_exception(
            now, ENTRY_STATE_UNKNOWN, f"{intent.order_ref}: {detail}", idea_id=intent.idea_id,
            order_ref=intent.order_ref,
        ):
            self.store.log(
                now, ENTRY_STATE_UNKNOWN, order_ref=intent.order_ref, idea_id=intent.idea_id,
                detail=detail, rule="an entry's fill is decided only from its own evidence",
            )

    def _rebuild(
        self, intent: Intent, rows: list[OrderRow]
    ) -> tuple[OrderIntent, list[OrderIntent]]:
        """Recreate exactly the orders recorded write-ahead (same refs, same prices, same sizes)."""
        assert intent.side is not None
        contract = _contract_from(intent.contract) or self.broker.resolve(
            Instrument(
                asset_class=self.store.position(intent.idea_id).asset_class, symbol=intent.symbol
            )
        )
        built = []
        for r in rows:
            built.append(
                OrderIntent(
                    order_ref=r.order_ref,
                    contract=contract,
                    side=OrderSide(r.side),
                    quantity=r.quantity,
                    order_type=OrderType(r.order_type),
                    limit_price=_dec(r.limit_price),
                    stop_price=_dec(r.stop_price),
                    tif=(
                        self.config.protective_tif
                        if r.role in (Role.STOP, Role.TARGET, Role.BACKSTOP)
                        else TimeInForce.DAY
                    ),
                    parent_ref=r.parent_ref,
                    reduce_only=r.role != Role.ENTRY,
                    condition=(
                        PriceCondition.model_validate_json(r.condition) if r.condition else None
                    ),
                )
            )
        return built[0], built[1:]

    def _paper_only_problem(self, idea_id: str, order_ref: str | None = None) -> list[str]:
        """An anchored entry may reach only a broker that declares SIM or PAPER; anything else
        (LIVE, no declaration) refuses and opens an ENTRY_ANCHOR_PAPER_ONLY exception."""
        env = broker_environment(self.broker)
        if env in ANCHOR_ENVIRONMENTS:
            return []
        label = env.value if env is not None else "UNDECLARED"
        now = self.clock()
        if self.store.raise_exception(
            now, ENTRY_ANCHOR_PAPER_ONLY,
            f"anchored entry refused: broker environment {label}; the entry rule is paper and "
            "simulation only", idea_id=idea_id, order_ref=order_ref,
        ):
            self.store.log(now, ENTRY_ANCHOR_PAPER_ONLY, idea_id=idea_id, order_ref=order_ref,
                           environment=label)
        return [ENTRY_ANCHOR_PAPER_ONLY, f"ENVIRONMENT:{label}"]

    def _paper_only_blocks(self, intent: Intent) -> bool:
        """The last step before submission: an anchored entry is never sent to a broker that does
        not declare SIM or PAPER, whatever happened before (a resend, a changed adapter)."""
        if _anchored_limit(_plan_of(intent.plan)) is None:
            return False
        reasons = self._paper_only_problem(intent.idea_id, intent.order_ref)
        if not reasons:
            return False
        now = self.clock()
        self.store.set_state(intent.order_ref, IntentState.REFUSED, now, reasons=reasons)
        for row in self.store.orders(intent.order_ref):
            self.store.update_order(row.order_ref, now, status="NotSubmitted")
        if intent.action == Action.OPEN:
            self.store.update_position(intent.idea_id, now, status="NOT_FILLED")
        return True

    def _halt_blocks(self, intent: Intent) -> bool:
        if not self.halted():
            return False
        now = self.clock()
        self.store.set_state(
            intent.order_ref, IntentState.HALTED, now, reasons=["HALT_SWITCH_PRESENT"]
        )
        for row in self.store.orders(intent.order_ref):
            self.store.update_order(row.order_ref, now, status="NotSubmitted")
        if intent.action == Action.OPEN:
            self.store.update_position(intent.idea_id, now, status="NOT_FILLED")
        self.store.log(
            now,
            "HALTED",
            order_ref=intent.order_ref,
            idea_id=intent.idea_id,
            halt_file=str(self.config.halt_file),
            detail="halt switch present; nothing submitted",
        )
        return True

    # ================================================================== protective orders

    def _maintain_protection(self, idea_id: str) -> None:
        """Size the idea's working stop/target to the ledger quantity less what is committed to
        exits that may be live (cancel when that is zero or the idea is flat), then confirm at the
        broker that a working stop covers exactly that quantity. Raises UNPROTECTED_POSITION
        otherwise. Never reports protection it has not seen."""
        pos = self.store.position(idea_id)
        if pos is None:
            return
        now = self.clock()
        try:
            open_by_ref = {o.order_ref: o for o in self.broker.open_orders()}
        except BrokerError as exc:
            self._protection_unverified(pos, str(exc))
            self._broker_unreadable("open_orders", exc)
            return
        refs = [r for r in (pos.stop_ref, pos.target_ref, pos.backstop_ref) if r]
        if pos.quantity == 0:
            if pos.status == "PENDING":
                return
            kept = {}
            for ref in refs:
                # Risk-reducing housekeeping; allowed even while halted.
                if ref in open_by_ref and not self._try(
                    lambda r=ref: self.broker.cancel(r),
                    "PROTECTIVE_CANCELLED",
                    idea_id,
                    ref,
                    reason="follower position is flat",
                ):
                    kept[ref] = open_by_ref[ref]
            if self.config.exit_validity_seconds is None:
                # Acceptance N-1: what may still sell after this check (a cancel not accepted).
                self._protective_cover[idea_id] = self._protective_listed(pos, kept)
            self.store.resolve_exceptions(now, UNPROTECTED_POSITION, idea_id=idea_id)
            self.store.resolve_exceptions(now, PROTECTION_UNVERIFIED, idea_id=idea_id)
            # Nothing is left to review once the idea is flat (review NOTE 5).
            self.store.resolve_exceptions(now, PROTECTIVE_TARGET_NOT_REPLACED, idea_id=idea_id)
            self.store.resolve_exceptions(now, EXIT_SEEN_AFTER_ITS_END, idea_id=idea_id)
            self.store.resolve_exceptions(now, EXIT_CANCELLED_TO_CONFIRM_END, idea_id=idea_id)
            self.store.resolve_exceptions(now, EXIT_FOUND_BEFORE_RESEND, idea_id=idea_id)
            self.store.resolve_exceptions(now, EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT,
                                          idea_id=idea_id)
            self.store.resolve_exceptions(now, STOP_WITHHELD_AFTER_SETTLEMENT, idea_id=idea_id)
            return
        # Default mode (the owner's c20a and settlement decisions, round 3): an exit that may
        # still work although its intent has ended counts as committed too (never a stop beside
        # it).
        live = self._maybe_live_exits(idea_id=idea_id)
        cover = max(pos.quantity - self.store.committed_exit_quantity(idea_id)
                    - sum(q for q, _, counted in live.values() if not counted), 0)
        # Review N1: the cover is also capped at what the BROKER holds in the contract, whatever
        # the ledger believes. None: the broker position could not be read (never size up then).
        broker_cover, floor, differs, attributed = self._broker_cover(pos, cover)
        reduced = False
        target = cover if broker_cover is None else min(cover, broker_cover)
        changed = False
        for ref in refs:
            o = open_by_ref.get(ref)
            if o is None or o.status == OrderStatus.PENDING_CANCEL:
                continue
            if broker_cover is None:
                want = min(cover, o.remaining)  # positions unreadable: never sized up
            else:
                # Up only to what the broker holds; down below the ledger only as far as the
                # corroborated floor (an exit fill in executions, or a lower position confirmed
                # over the settle period). A position read alone never reduces protection.
                want = min(max(target, floor), max(o.remaining, target))
            if want == 0:
                # Everything held is committed to working exits, or the broker holds nothing to
                # cover: a child would over-commit (it could open a position if it triggered).
                done = self._try(
                    lambda r=ref: self.broker.cancel(r),
                    "PROTECTIVE_CANCELLED",
                    idea_id,
                    ref,
                    reason="position fully committed to working exits" if cover == 0
                    else CUT_STOP_REASON,
                )
                if done and cover == 0:  # both exit modes (see _net_exit)
                    self._mark_stop_cancelled_for_exits(idea_id, ref)
                changed |= done
                reduced |= done and cover > 0
                continue
            # Allowed under the halt: sizing protection to the position never adds exposure.
            if o.remaining != want and self._try(
                lambda o=o, w=want: self.broker.modify(o.order_ref, quantity=o.filled_quantity + w),
                "PROTECTIVE_RESIZED",
                idea_id,
                ref,
                before=o.remaining,
                after=want,
                ledger_cover=cover,
                broker_cover=broker_cover,
            ):
                changed = True
                reduced |= want < min(o.remaining, cover)
        if reduced and attributed:
            # Each execution explains one reduction, for one idea, once (review P1).
            self.store.log(
                now, "EXECUTION_ATTRIBUTED", idea_id=idea_id, exec_ids=attributed,
                rule="an exit execution after the idea's last ledger change explained this "
                "reduction of its cover; it explains nothing again",
            )
        if changed:
            try:
                open_by_ref = {o.order_ref: o for o in self.broker.open_orders()}
            except BrokerError as exc:
                self._protection_unverified(pos, str(exc))
                self._broker_unreadable("open_orders", exc)
                return
        for ref in refs:
            o = open_by_ref.get(ref)
            if o is not None:
                self.store.update_order(ref, now, status=o.status.value, quantity=o.quantity)
        if self.config.exit_validity_seconds is None:
            # DECIDED 62, point 3: what the bot's own working stop covers now, after this check's
            # own changes (read by the cycle's alert, ``_alert_without_stop``).
            s = open_by_ref.get(pos.stop_ref) if pos.stop_ref else None
            side = OrderSide.SELL if pos.position_side == PositionSide.LONG else OrderSide.BUY
            self._stop_cover[idea_id] = s.remaining if s is not None and s.working \
                and s.status != OrderStatus.PENDING_CANCEL and s.side == side else 0
            self._protective_cover[idea_id] = self._protective_listed(
                pos, {r: open_by_ref[r] for r in refs if r in open_by_ref})
        if pos.stop_price is None:
            return
        if broker_cover is None:
            self._protection_unverified(pos, "broker positions unreadable: cover never sized up")
            return
        # This check succeeded after every fill applied so far: its verdict is the protection.
        self.store.resolve_exceptions(now, PROTECTION_UNVERIFIED, idea_id=idea_id)
        if cover == 0:
            # Fully committed to working exits; no stop may work beside them (never CONFIRMED).
            self.store.update_position(idea_id, now, protection="EXITING")
            return
        # CONFIRMED needs the fills read after the working orders: a fill the ledger has not applied
        # yet means the working-orders view may describe a position that no longer exists (F1).
        # The executions held for an earlier version's unfinished declaration are not late: they
        # wait on purpose, and DECLARED_FILL_FROM_EARLIER_VERSION (blocking) names them.
        mine = {r.order_ref for r in self.store.orders() if r.idea_id == idea_id} \
            - self._held_declared
        try:
            late = [
                f.exec_id
                for f in self.broker.executions()
                if f.order_ref in mine and not self.store.has_fill(f.exec_id)
            ]
        except BrokerError as exc:
            self._protection_unverified(pos, str(exc))
            self._broker_unreadable("executions", exc)
            return
        if late:
            self.store.update_position(idea_id, now, protection="UNKNOWN")
            self.store.log(
                now, "PROTECTION_CHECK_STALE", idea_id=idea_id, unapplied=late,
                rule="fills arrived after the working-orders read; checked again next sync",
            )
            return
        stop = open_by_ref.get(pos.stop_ref) if pos.stop_ref else None
        exit_side = OrderSide.SELL if pos.position_side == PositionSide.LONG else OrderSide.BUY
        # Review F3: type, side, quantity AND price against the ledger's confirmed stop. A
        # reference-triggered stop is confirmed only as a working conditional exit in the right
        # contract, on the right reference series, direction and trigger level (multi-asset).
        price_ok = stop is not None and self._stop_matches(stop, pos)
        # A PreSubmitted child is present only once its parent's fill is established by the
        # parent's own executions (at IBKR it is PreSubmitted before the fill as well).
        parent_ok = stop is not None and (
            stop.status != OrderStatus.PRE_SUBMITTED
            or self.store.filled_quantity(stop.parent_ref or pos.stop_ref.rsplit(".", 1)[0]) > 0
        )
        backstop_problem = self._backstop_problem(pos, open_by_ref, target, exit_side)
        if (
            differs is None
            and stop is not None
            and stop.working
            and stop.status != OrderStatus.PENDING_CANCEL
            and stop.remaining == cover
            and stop.side == exit_side
            and price_ok
            and parent_ok
            and backstop_problem is None
        ):
            self.store.update_position(idea_id, now, protection="CONFIRMED")
            if self.store.resolve_exceptions(now, UNPROTECTED_POSITION, idea_id=idea_id):
                self.store.log(now, "PROTECTION_RESTORED", order_ref=pos.stop_ref, idea_id=idea_id)
            if self.config.exit_validity_seconds is None and not live:
                # Round 3, S-C: the default mode's records about shares without a working stop
                # resolve whenever no share is uncovered (the stop covers all the bot's own exits
                # leave, and no exit that may still work is counted), whatever the protection
                # was before (an update that matches nothing writes nothing). Rule R: an exit of
                # unknown outcome is such an exit too (DECIDED 61, decision 5).
                if not self._unknown_exits(idea_id=idea_id):
                    self.store.resolve_exceptions(now, EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT,
                                                  idea_id=idea_id)
                self.store.resolve_exceptions(now, STOP_WITHHELD_AFTER_SETTLEMENT,
                                              idea_id=idea_id)
            return
        self.store.update_position(idea_id, now, protection="UNPROTECTED")
        detail = (
            f"ledger holds {pos.quantity} ({cover} not committed to exits); working stop covers "
            f"{stop.remaining if stop else 0} ({stop.status.value if stop else 'absent'})"
        )
        if stop is not None and not price_ok:
            working = (
                f"condition {stop.condition.direction.value} {stop.condition.trigger_price} on "
                f"{stop.condition.contract.contract_key}" if stop.condition
                else f"{stop.order_type.value} {stop.stop_price}"
            )
            detail += f"; STOP_PRICE_MISMATCH: working stop {working}, ledger {pos.stop_price}"
        if backstop_problem:
            detail += f"; {backstop_problem}"
        if differs is not None:
            detail += f"; {differs}"
        if self.store.raise_exception(
            now, UNPROTECTED_POSITION, detail, idea_id=idea_id, order_ref=pos.stop_ref
        ):
            self.store.log(
                now, UNPROTECTED_POSITION, order_ref=pos.stop_ref, idea_id=idea_id, detail=detail
            )

    def _broker_cover(
        self, pos: LedgerPosition, cover: int
    ) -> tuple[int | None, int | None, str | None, list[str]]:
        """Review N1, asymmetric. Returns (up, floor, differs):

        * ``up``: the most protective cover the BROKER's position supports. The broker's position
          in the contract, on the idea's side, less every exit that may be live, is shared among
          the contract's open ideas in a fixed order, each taking at most its ledger cover. Cover
          is never placed or sized above it.
        * ``floor``: the least cover the evidence allows. The ledger cover, less the exit-side
          executions in the contract the ledger has not applied (someone else's fill, visible at
          the broker); or ``up`` once the same differing position has been read on at least
          ``exit_no_trace_lookups`` consecutive successful reads spread over ``settle_seconds``.
          A position read alone never lowers cover below the ledger.
        * ``differs``: why the broker's position differs from the ledger (None when it does not).

        (None, None, None) when the positions cannot be read: nothing is sized up then."""
        key = self._key_of(pos.symbol, pos.asset_class, pos.contract_key)
        now = self.clock()
        try:
            net = sum(
                p.quantity for p in self.broker.positions() if p.contract.contract_key == key
            )
        except BrokerError as exc:
            self._broker_unreadable("positions", exc)
            return None, None, None, []
        sign = 1 if pos.position_side == PositionSide.LONG else -1
        same = sorted(
            (
                p for p in self.store.positions()
                if p.quantity > 0 and p.position_side == pos.position_side
                and self._key_of(p.symbol, p.asset_class, p.contract_key) == key
            ),
            key=lambda p: p.idea_id,
        )
        ledger_net = sum(
            (1 if p.position_side == PositionSide.LONG else -1) * p.quantity
            for p in self.store.positions()
            if p.quantity > 0 and self._key_of(p.symbol, p.asset_class, p.contract_key) == key
        )
        committed = {
            p.idea_id: self.store.committed_exit_quantity(p.idea_id) + sum(
                q for q, _, counted in self._maybe_live_exits(idea_id=p.idea_id).values()
                if not counted)
            for p in same
        }
        # Review P1: an execution explains a reduction only if it is on the exit side, in this
        # contract, unapplied by the ledger, after the idea's last ledger change (by its own
        # broker timestamp), never attributed before, and only up to the ledger/broker gap.
        exit_side = OrderSide.SELL if sign == 1 else OrderSide.BUY
        gap = max(sign * (ledger_net - net), 0)
        candidates = []
        if gap:  # only a broker position below the ledger needs explaining
            consumed = self._attributed_executions()
            try:
                candidates = sorted(
                    (
                        f for f in self.broker.executions()
                        if f.contract.contract_key == key and f.side == exit_side
                        and not self.store.has_fill(f.exec_id) and f.exec_id not in consumed
                    ),
                    key=lambda f: (f.executed_at, f.exec_id),
                )
            except BrokerError:
                candidates = []  # no corroboration from executions this time
        budget = max(sign * net, 0) - sum(committed.values())
        mine = mine_explained = 0
        mine_used: list[str] = []
        taken: set[str] = set()
        for p in same:
            own = max(p.quantity - committed[p.idea_id], 0)
            share = max(min(own, budget), 0)
            budget -= share
            changed_at = self._last_ledger_change(p.idea_id) if candidates else None
            took, used = 0, []
            for f in candidates:
                if f.exec_id in taken or (changed_at is not None and f.executed_at <= changed_at):
                    continue
                room = min(own - took, gap)
                if room <= 0:
                    break
                took += min(f.quantity, room)
                gap -= min(f.quantity, room)
                used.append(f.exec_id)
                taken.add(f.exec_id)
            if p.idea_id == pos.idea_id:
                mine, mine_explained, mine_used = share, took, used
        self._note_held(key, net, now)
        run = self._position_runs.get(key)
        if net == ledger_net:
            self._position_runs.pop(key, None)
        elif run is None or run[-1][1] != net:
            self._position_runs[key] = run = [(now, net)]
        elif run[-1][0] != now:
            run.append((now, net))
        confirmed = (
            net != ledger_net
            and len(run) >= self.config.exit_no_trace_lookups
            and (run[-1][0] - run[0][0]).total_seconds() >= self.config.settle_seconds
        )
        floor = mine if confirmed else max(cover - mine_explained, 0)
        differs = None
        if net != ledger_net:
            if confirmed:
                how = (f"the lower position is confirmed by {len(run)} reads over "
                       f"{(run[-1][0] - run[0][0]).total_seconds():g} s")
            elif mine_explained:
                how = f"{mine_explained} of the reduction is explained by broker executions"
            else:
                how = (f"a position read alone never reduces cover; {len(run)} consecutive reads "
                       "so far")
            differs = (
                f"BROKER_POSITION_DIFFERS: broker holds {net} in {key}, ledger {ledger_net}; "
                f"cover is never sized above what both show ({mine}) and never reduced below "
                f"{floor} ({how}); anything held beyond the ledger is left uncovered"
            )
        return mine, floor, differs, (mine_used if mine_explained else [])

    def _attributed_executions(self) -> set[str]:
        """Executions already used to explain a reduction of cover (each explains one, once).
        The owner's decision 61, point 3: an execution an operator attributed to an idea (in
        whole or in part) is in the ledger already, so it explains no reduction of cover again;
        one used here first may still be attributed by an operator afterwards (this use moved no
        ledger, only a stop)."""
        out: set[str] = set()
        for e in self.store.journal():
            if e.event == "EXECUTION_ATTRIBUTED":
                out.update(e.detail.get("exec_ids", []))
        return out | self.store.attributed_exec_ids()

    def _last_ledger_change(self, idea_id: str) -> datetime | None:
        """When the quantity being protected was last set: the idea's latest fill (by broker
        time) or operator settlement or correction of it."""
        times = [
            datetime.fromisoformat(f["executed_at"]) for f in self.store.fills()
            if f["idea_id"] == idea_id
        ]
        times += [
            e.at for e in self.store.journal()
            if e.idea_id == idea_id and e.event in (
                "OPERATOR_SETTLEMENT", "OPERATOR_SETTLEMENT_CORRECTED",
                "DECLARED_FILL_PARTIAL", "DECLARED_FILL_REPLACED",
            )
        ]
        return max(times) if times else None

    @staticmethod
    def _stop_matches(stop: BrokerOrder, pos: LedgerPosition) -> bool:
        level = _dec(pos.stop_price)
        if pos.protection_series != "REFERENCE":
            return stop.order_type == OrderType.STP and stop.condition is None \
                and stop.stop_price == level
        c = stop.condition
        long = pos.position_side == PositionSide.LONG
        want = ConditionDirection.BELOW if long else ConditionDirection.ABOVE
        return (
            c is not None
            and c.contract.contract_key == pos.reference_key
            and c.direction == want
            and c.trigger_price == level
            and stop.order_type == c.released_order_type
            and (pos.contract_key is None or stop.contract.contract_key == pos.contract_key)
        )

    @staticmethod
    def _backstop_problem(pos, open_by_ref, cover: int, exit_side: OrderSide) -> str | None:
        """A required backstop counts only as a working STP in the execution contract at the
        ledger's backstop price covering the same quantity as the stop."""
        if not pos.backstop_ref:
            return None
        b = open_by_ref.get(pos.backstop_ref)
        if (
            b is None
            or not b.working
            or b.status == OrderStatus.PENDING_CANCEL
            or b.order_type != OrderType.STP
            or b.side != exit_side
            or b.remaining != cover
            or b.stop_price != _dec(pos.backstop_price)
        ):
            have = f"{b.order_type.value} {b.stop_price} x{b.remaining}" if b else "absent"
            return f"BACKSTOP_NOT_CONFIRMED: want STP {pos.backstop_price} x{cover}, have {have}"
        return None

    def _protection_unverified(self, pos: LedgerPosition, error: str) -> None:
        """The broker could not be read: protection is UNKNOWN until a later check succeeds."""
        now = self.clock()
        self.store.log(now, "PROTECTION_CHECK_FAILED", idea_id=pos.idea_id, error=error)
        if pos.quantity == 0 or pos.stop_price is None:
            return
        self.store.update_position(pos.idea_id, now, protection="UNKNOWN")
        detail = f"ledger holds {pos.quantity}; open orders unreadable after the last fill: {error}"
        if self.store.raise_exception(
            now, PROTECTION_UNVERIFIED, detail, idea_id=pos.idea_id, order_ref=pos.stop_ref
        ):
            self.store.log(
                now, PROTECTION_UNVERIFIED, order_ref=pos.stop_ref, idea_id=pos.idea_id,
                detail=detail,
            )

    def _protection(self, idea_id: str) -> str:
        """CONFIRMED only when a successful broker check after the last fill saw the stop."""
        pos = self.store.position(idea_id)
        if pos is None or pos.stop_price is None:
            return "NOT_REQUIRED"
        open_ = self.store.exceptions(open_only=True)
        if any(e.kind == UNPROTECTED_POSITION and e.idea_id == idea_id for e in open_):
            return "UNPROTECTED"
        if pos.quantity == 0:
            return "PENDING" if pos.status == "PENDING" else "NOT_REQUIRED"
        if any(e.kind == BROKER_STATE_UNKNOWN for e in open_):
            return "UNKNOWN"
        if pos.protection in ("CONFIRMED", "EXITING"):
            return pos.protection
        return "UNKNOWN"

    def _apply_modify(self, intent: Intent, *, recovering: bool = False) -> None:
        """Amend the working stop/target to absolute prices, then confirm them at the broker.
        An absolute-price amendment is idempotent: re-issuing it after a lost ack cannot double up.
        """
        pos = self.store.position(intent.idea_id)
        now = self.clock()
        reference_series = pos.protection_series == "REFERENCE"
        level_field = "trigger_price" if reference_series else "stop_price"
        plan = _plan_of(intent.plan)
        wanted = [
            (pos.stop_ref, level_field, _dec(intent.stop_price)),
            (pos.target_ref, "trigger_price" if reference_series else "limit_price",
             _dec(intent.target_price)),
            (pos.backstop_ref, "stop_price", plan.backstop_stop if plan else None),
        ]
        wanted = [(ref, field, price) for ref, field, price in wanted if price is not None and ref]
        try:
            open_by_ref = {o.order_ref: o for o in self.broker.open_orders()}
        except BrokerError as exc:
            self._mark_unresolved(intent, "LOOKUP_FAILED", str(exc))
            return
        pending = [
            (r, f, p) for r, f, p in wanted if r in open_by_ref and _field(open_by_ref[r], f) != p
        ]
        missing = [r for r, _, _ in wanted if r not in open_by_ref]
        if missing:
            self._modify_failed(intent, f"protective order not working at broker: {missing}")
            return
        if pending:
            if recovering:
                self.store.log(
                    now,
                    "AMENDMENT_NOT_SEEN",
                    order_ref=intent.order_ref,
                    idea_id=intent.idea_id,
                    rule="absolute-price amendment is idempotent; re-issuing",
                )
            if self._halt_blocks(intent):
                return
            self.store.set_state(intent.order_ref, IntentState.RECORDED, now, attempts_delta=1)
            for ref, field, price in pending:
                self.store.log(self.clock(), "AMEND_SUBMIT", order_ref=ref, idea_id=intent.idea_id)
                try:
                    if field == "trigger_price":
                        amend = getattr(self.broker, "modify_condition", None)
                        if not callable(amend):
                            raise BrokerError("broker cannot amend price conditions")
                        amend(ref, trigger_price=price)
                    else:
                        self.broker.modify(ref, **{field: price})
                    self.store.log(
                        self.clock(),
                        "AMEND",
                        order_ref=ref,
                        idea_id=intent.idea_id,
                        **{field: str(price)},
                    )
                except AckLost as exc:
                    self._mark_unresolved(intent, "ACK_LOST", str(exc))
                    if not recovering:
                        self._apply_modify(self.store.intent(intent.order_ref), recovering=True)
                    return
                except BrokerError as exc:
                    self._modify_failed(intent, str(exc))
                    return
            try:
                open_by_ref = {o.order_ref: o for o in self.broker.open_orders()}
            except BrokerError as exc:
                self._mark_unresolved(intent, "LOOKUP_FAILED", str(exc))
                return
        unconfirmed = [
            r for r, f, p in wanted if r not in open_by_ref or _field(open_by_ref[r], f) != p
        ]
        if unconfirmed:
            self._modify_failed(intent, f"amendment not visible at broker: {unconfirmed}")
            return
        fields = {}
        for ref, field, price in wanted:
            column = "limit_price" if field == "limit_price" else "stop_price"
            self.store.update_order(
                ref, now, status=open_by_ref[ref].status.value, **{column: str(price)}
            )
            if ref == pos.backstop_ref:
                fields["backstop_price"] = str(price)
            elif ref == pos.stop_ref:
                fields["stop_price"] = str(price)
            else:
                fields["target_price"] = str(price)
        if plan is not None and plan.publisher_stop is not None:
            fields["publisher_stop"] = str(plan.publisher_stop)
        self.store.update_position(intent.idea_id, now, **fields)
        self.store.set_state(intent.order_ref, IntentState.APPLIED, now)
        self.store.log(
            self.clock(),
            "AMENDMENT_CONFIRMED",
            order_ref=intent.order_ref,
            idea_id=intent.idea_id,
            **fields,
        )

    def _modify_failed(self, intent: Intent, detail: str) -> None:
        now = self.clock()
        self.store.set_state(
            intent.order_ref, IntentState.REJECTED, now, reasons=[MODIFY_NOT_CONFIRMED]
        )
        self.store.raise_exception(
            now, MODIFY_NOT_CONFIRMED, detail, idea_id=intent.idea_id, order_ref=intent.order_ref
        )
        self.store.log(
            now,
            MODIFY_NOT_CONFIRMED,
            order_ref=intent.order_ref,
            idea_id=intent.idea_id,
            detail=detail,
        )

    # ================================================================== checks and helpers

    def _entry_checks(
        self,
        contract: ContractRef,
        side: OrderSide,
        qty: int,
        reference: str | None,
        idea_id: str,
        now: datetime,
        exclude_ref: str | None = None,
        fixed_limit: Decimal | None = None,
        anchor_quote_age: float | None = None,
        anchor_stop: Decimal | None = None,
        anchor_stop_distance: str | None = None,
        risk_stop: Decimal | None = None,
        risk_backstop: Decimal | None = None,
        risk_plan: ExecutionPlan | None = None,
        action: Action = Action.OPEN,
    ) -> tuple[Decimal | None, list[str]]:
        """Broker-quote sanity, the price collar and exposure caps, before any entry or add.
        Returns the collar-bounded limit price, or the reasons to refuse. ``fixed_limit`` is the
        gateway's anchored entry limit (entry_rule REFERENCE_AS_COLLAR): the marketable side of
        the quote it decided on. It is sent as it is; the fresh quote must still lie inside the
        policy collar around it, so a market that moved since the decision is refused, and it must
        pass the gateway's per-side rule again (``anchor_quote_problem``: LIVE, both sides on tick
        and uncrossed, each side no older than ``anchor_quote_age``)."""
        key = contract.contract_key
        blocked = self._instrument_block(contract)
        if blocked:
            return None, [f"INSTRUMENT_BLOCKED_{blocked}"]
        if any(
            i.action in (Action.OPEN, Action.ADD)
            and ((i.contract_key == key) if i.contract_key else (i.symbol == contract.symbol))
            and i.order_ref != exclude_ref
            for i in self.store.intents(UNRESOLVED_STATES)
        ):
            # Review F5: while an entry or add of unknown outcome may be live, nothing is added.
            return None, [UNRESOLVED_ENTRY_IN_INSTRUMENT]
        q, problem = self._usable_quote(contract, now)
        if problem:
            return None, [problem]
        if fixed_limit is not None:
            refused = self._paper_only_problem(idea_id)
            if refused:
                return None, refused
            if not finite_positive(anchor_quote_age) \
                    or anchor_quote_age > ANCHOR_MAX_QUOTE_AGE_CEILING_SECONDS:
                return None, [ANCHOR_RULE_INCOMPLETE]
            stale = anchor_quote_problem(q.bid, q.ask, q.bid_at, q.ask_at, q.quality, now,
                                         anchor_quote_age, contract.min_tick)
            if stale:
                return None, stale
        ref = _dec(reference)
        if ref is None:
            return None, ["ENTRY_REFERENCE_MISSING"]
        buy = side == OrderSide.BUY
        price = q.ask if buy else q.bid
        band = self.policy.max_price_deviation_pct / Decimal(100)
        if abs(price - ref) / ref > band:
            return None, ["BROKER_QUOTE_OUTSIDE_COLLAR"]
        # The owner's clarification (12 November 2026): the collar above is a REJECTION boundary
        # between the fresh executable quote and the stated entry, never the price sent. An
        # explicit entry's limit is the publisher's stated entry price itself, snapped to the
        # tick never past it (a buy limit down, a sell limit up): a buy whose ask is above the
        # stated price rests at it. An anchored entry sends the gateway's limit (the fresh
        # executable quote side inside the owner's anchor limits).
        limit = (
            fixed_limit if fixed_limit is not None
            else snap_to_tick(ref, contract.min_tick, ROUND_FLOOR)
            if buy
            else snap_to_tick(ref, contract.min_tick, ROUND_CEILING)
        )
        if anchor_stop_distance:
            # The family stop rule at the last check, explicit and anchored alike: the held stop
            # within the limit of the limit actually sent (recomputed here for an explicit entry).
            pct = stop_distance_limit(anchor_stop_distance)
            if pct is None:
                return None, [ANCHOR_RULE_INCOMPLETE]
            if anchor_stop is None:
                return None, ["PROTECTIVE_STOP_MISSING"]
            far = stop_distance_problem(anchor_stop, limit, pct, STOP_TOO_FAR_FROM_LIMIT)
            if far:
                return None, far
        mult = contract.multiplier
        pos = self.store.position(idea_id)
        idea_notional = price * ((pos.quantity if pos else 0) + qty) * mult
        caps: list[str] = []
        gross: Decimal | None = None
        new = limit * qty * mult
        if idea_notional > self.policy.max_notional_usd:
            # The gateway's per-idea notional, with the contract multiplier it cannot see.
            caps = [f"NOTIONAL_LIMIT:{idea_notional}>{self.policy.max_notional_usd}"]
        else:
            per_cap = self.policy.max_instrument_exposure_usd or self.policy.max_notional_usd
            try:
                symbol_exposure, total_exposure = self._exposure(contract, exclude_ref, now)
            except BrokerError as exc:
                self._broker_unreadable("positions", exc)
                return None, ["BROKER_POSITIONS_UNAVAILABLE"]
            gross = total_exposure + new
            if symbol_exposure + new > per_cap:
                caps = [f"INSTRUMENT_EXPOSURE_CAP:{symbol_exposure + new}>{per_cap}"]
            elif total_exposure + new > self.policy.max_aggregate_exposure_usd:
                cap = self.policy.max_aggregate_exposure_usd
                caps = [f"AGGREGATE_EXPOSURE_CAP:{total_exposure + new}>{cap}"]
        # The independent risk gates, all nine, with every input (docs/RISK_GATES.md). Their
        # failures are added to any cap refusal above, never replaced by it.
        entry, stop, in_reference = risk_levels(risk_plan, limit, risk_stop, risk_backstop)
        risk = self._risk_gates(contract, side, qty, entry, None if in_reference else price,
                                idea_id, now, exclude_ref, stop=stop,
                                family=risk_plan.family if risk_plan else None, action=action,
                                anchored=fixed_limit is not None, gross=gross, exec_price=limit,
                                reference_series=in_reference)
        if caps or risk:
            return None, caps + risk
        return limit, []

    def _risk_gates(self, contract: ContractRef, side: OrderSide, qty: int,
                    limit: Decimal | None, touch: Decimal | None, idea_id: str, now: datetime,
                    exclude_ref: str | None, *, stop: Decimal | None, family: str | None,
                    action: Action, anchored: bool, gross: Decimal | None,
                    exec_price: Decimal | None = None,
                    reference_series: bool = False) -> list[str]:
        """Evaluate the nine risk gates for one entry or add as it would be sent, journal the
        report (RISK_GATES: numbers and codes only) and return its refusal reasons ([] = pass).
        Under the cash baseline (no [risk] table) nothing is read for them: no account values,
        no portfolio, no quote. Any fault refuses this entry with RISK_GATES_ERROR and never
        escapes, so the cycle (sync, fills, protection, exits) goes on."""
        policy = self.policy.risk
        try:
            report = self._risk_report(contract, side, qty, limit, touch, idea_id, now,
                                       exclude_ref, stop=stop, family=family, action=action,
                                       anchored=anchored, exec_price=exec_price,
                                       reference_series=reference_series)
            if policy is None and gross is not None:
                # The baseline records the exposure the caps measured; with no account read
                # there is no equity figure, so economic leverage stays unknown.
                report = dataclasses.replace(report, gross_notional=gross)
        except Exception as exc:  # noqa: BLE001 - refuse this entry, never stop the cycle
            report = risk_error_report("EXECUTION", policy is None)
            with contextlib.suppress(Exception):
                self.store.log(now, "RISK_GATES_ERROR", idea_id=idea_id,
                               error=type(exc).__name__)
        with contextlib.suppress(Exception):
            self.store.log(now, "RISK_GATES", idea_id=idea_id, **report.record())
        return report.reasons()

    def _risk_report(self, contract, side, qty, limit, touch, idea_id, now, exclude_ref, *,
                     stop, family, action, anchored, exec_price, reference_series):
        policy = self.policy.risk
        long = side == OrderSide.BUY
        # A mapped family's terms; without a plan, the family named by the contract's symbol and
        # of its security type (a stock family is named by its symbol), else none.
        terms = self.risk_families.get(family) if family else next(
            (t for t in self.risk_families.values()
             if t.family == contract.symbol and t.sec_type == contract.sec_type), None)
        if terms is None:
            terms = FamilyRiskTerms(family=family, sec_type=contract.sec_type,
                                    multiplier=Decimal(1) if contract.sec_type == "STK" else None)
        held = Decimal(0)
        pos = self.store.position(idea_id)
        if action == Action.ADD and pos is not None and pos.quantity > 0:
            # The idea's existing units, in the series its stop is in: from the average price,
            # or (a reference-series stop) from this add's own reference level.
            start = limit if reference_series else _dec(pos.avg_price)
            held_risk = dollar_risk(start, stop, contract.multiplier, pos.quantity, long)
            held = held_risk if held_risk is not None else Decimal(0)
            if held_risk is None and policy is not None:
                stop = None  # the idea's own risk is unknown: refuse (RISK_STOP_UNKNOWN)
        proposal = Proposal(sec_type=contract.sec_type, side="LONG" if long else "SHORT",
                            units=qty, entry=limit, stop=stop, multiplier=contract.multiplier,
                            currency=contract.currency, touch=limit if touch is None else touch,
                            anchored=anchored,
                            action="ADD" if action == Action.ADD else "OPEN", held_risk=held,
                            exec_price=exec_price, reference_series=reference_series)
        env = broker_environment(self.broker)
        snapshot = account_values(self.broker) if policy is not None else None
        portfolio = self._risk_portfolio(exclude_ref, now) if policy is not None else None
        return evaluate_risk(policy, terms, proposal, account=snapshot, portfolio=portfolio,
                             environment=env.value if env is not None else None, now=now)

    def _risk_portfolio(self, exclude_ref: str | None, now: datetime) -> list[Exposure] | None:
        """Every open position (ledger and broker-only) and working entry, for the risk gates
        (G1, G3, G5, G6). None when the broker positions cannot be read (the gates then refuse)."""
        out: list[Exposure] = []
        ledger: dict[str, int] = {}
        try:
            broker_positions = self.broker.positions()
        except BrokerError:
            return None
        for p in self.store.positions():
            if p.quantity <= 0:
                continue
            stored = _contract_from(p.contract)
            key = self._key_of(p.symbol, p.asset_class, p.contract_key)
            ledger[key] = ledger.get(key, 0) + p.quantity
            contract = stored or Instrument(asset_class=p.asset_class, symbol=p.symbol)
            mult = stored.multiplier if stored else Decimal(1)
            sec = stored.sec_type if stored else "STK"
            avg = _dec(p.avg_price)
            stop = _dec(p.backstop_price if p.protection_series == "REFERENCE" else p.stop_price)
            out.append(Exposure(
                sec_type=sec, units=p.quantity, mark=self._mark(contract, avg, now),
                short=p.position_side == PositionSide.SHORT,
                multiplier=mult, entry=avg, stop=stop,
                protected=self._protection(p.idea_id) in ("CONFIRMED", "EXITING"),
                margin_initial=self.risk_margin_by_symbol.get(p.symbol),
                currency=stored.currency if stored else "USD"))
        for bp in broker_positions:
            extra = abs(bp.quantity) - ledger.get(bp.contract.contract_key, 0)
            if extra > 0:  # a broker-only position: no known stop, unbounded risk
                out.append(Exposure(
                    sec_type=bp.contract.sec_type, units=extra, short=bp.quantity < 0,
                    mark=self._mark(bp.contract, bp.avg_cost, now),
                    multiplier=bp.contract.multiplier, entry=bp.avg_cost, stop=None,
                    protected=False,
                    margin_initial=self.risk_margin_by_symbol.get(bp.contract.symbol),
                    currency=bp.contract.currency))
        for intent in self.store.intents(UNRESOLVED_STATES | {IntentState.WORKING}):
            if intent.action not in (Action.OPEN, Action.ADD) or intent.order_ref == exclude_ref:
                continue
            price = _dec(intent.limit_price)
            left = intent.quantity - self.store.filled_quantity(intent.order_ref)
            if price is None or left <= 0:
                continue
            stored = _contract_from(intent.contract)
            mult = stored.multiplier if stored else Decimal(1)
            sec = stored.sec_type if stored else "STK"
            plan = _plan_of(intent.plan)
            idea = self.store.position(intent.idea_id)
            if intent.action == Action.OPEN and plan is not None:
                stop = plan.backstop_stop if plan.protection_series == "REFERENCE" else plan.stop
            elif intent.action == Action.OPEN:
                stop = _dec(intent.stop_price)
            else:
                stop = _dec(idea.stop_price) if idea else None
            buy = intent.side == OrderSide.BUY.value
            out.append(Exposure(
                sec_type=sec, units=left, mark=price, multiplier=mult, entry=price, stop=stop,
                short=not buy,
                margin_initial=self.risk_margin_by_symbol.get(intent.symbol),
                buy_cost=price * left * mult if buy and sec not in ("FUT", "CFD") else Decimal(0),
                currency=stored.currency if stored else "USD"))
        return out

    def _mark(
        self, contract: ContractRef | Instrument, fallback: Decimal | None, now: datetime
    ) -> Decimal:
        """The quote midpoint when a usable quote is available, otherwise the larger known cost."""
        if isinstance(contract, Instrument):
            contract, problem = self._resolve_contract(contract)
            if problem:
                return fallback or Decimal(0)
        q, problem = self._usable_quote(contract, now)
        if problem:
            return fallback or Decimal(0)
        return (q.bid + q.ask) / 2

    def _usable_quote(
        self, contract: ContractRef, now: datetime | None
    ) -> tuple[BrokerQuote | None, str | None]:
        """The broker's own quote, if it is fresh, of an accepted quality, positive and uncrossed.
        ``now`` None: the age is measured at the service clock read AFTER the quote returned (an
        exit at the touch), so it is never smaller than the age at the read itself."""
        try:
            q: BrokerQuote = self.broker.quote(contract)
        except BrokerError:
            return None, "BROKER_QUOTE_UNAVAILABLE"
        if now is None:
            now = self.clock()
        if q.quality == QuoteQuality.UNAVAILABLE:
            return None, "BROKER_QUOTE_UNAVAILABLE"
        if q.quality not in self.config.accepted_quote_qualities:
            return None, f"BROKER_QUOTE_QUALITY_{q.quality.value}"
        age = (now - q.received_at).total_seconds()
        if age > self.policy.max_quote_age_seconds or age < -5:
            return None, "BROKER_QUOTE_STALE"
        if q.bid is None or q.ask is None or q.bid <= 0 or q.ask <= 0:
            return None, "BROKER_QUOTE_NON_POSITIVE"
        if q.bid > q.ask:
            return None, "BROKER_QUOTE_CROSSED"
        return q, None

    def _exit_limit(
        self, contract: ContractRef, side: OrderSide, now: datetime
    ) -> tuple[Decimal | None, str | None]:
        """A marketable limit for an exit: the touch it trades against (bid for a sell, ask for a
        buy) moved by the policy collar, so it fills now but never far from a fresh reference.
        Under ``exit_price_policy="TOUCH"`` the touch itself, snapped so that it is never through
        the observed touch (a sell up, a buy down), its age measured after the read."""
        touch = self.config.exit_price_policy == "TOUCH"
        q, problem = self._usable_quote(contract, None if touch else now)
        if problem:
            return None, problem
        tick = contract.min_tick
        if touch:
            if side == OrderSide.SELL:
                return snap_to_tick(q.bid, tick, ROUND_CEILING), None
            return snap_to_tick(q.ask, tick, ROUND_FLOOR), None
        band = self.policy.max_price_deviation_pct / Decimal(100)
        if side == OrderSide.SELL:  # snapped up / down: always inside the collar
            return snap_to_tick(q.bid * (1 - band), tick, ROUND_CEILING), None
        return snap_to_tick(q.ask * (1 + band), tick, ROUND_FLOOR), None

    def _instrument_block(self, contract: ContractRef) -> str | None:
        """The first open exception, of a kind in ``INSTRUMENT_BLOCKING_KINDS``, on any idea in this
        contract: while it is open no new exposure is taken in that instrument (review R2, F2)."""
        key = contract.contract_key
        in_instrument = {
            p.idea_id
            for p in self.store.positions()
            if self._key_of(p.symbol, p.asset_class, p.contract_key) == key
        }
        open_ = [
            e for e in self.store.exceptions(open_only=True) if e.idea_id in in_instrument
            and not (e.kind == SETTLEMENT_DIFFERS_FROM_BROKER
                     and not e.detail.startswith(QUANTITY_DIFFERS))
        ]
        for kind in INSTRUMENT_BLOCKING_KINDS:
            if any(e.kind == kind for e in open_):
                return kind
        return None

    def _exposure(
        self, contract: ContractRef, exclude_ref: str | None = None, now: datetime | None = None
    ) -> tuple[Decimal, Decimal]:
        """Gross exposure per contract (keyed by ``contract_key``, never by symbol): the larger of
        the follower ledger's and the broker's position (a broker-only position counts), valued
        at quantity x the current quote x the contract multiplier when a usable quote is available
        and at cost otherwise (review S3); plus every non-terminal entry or add at its limit
        (``exclude_ref``: the intent being checked for its own resend). Returns the exposure in
        ``contract`` and the total. Raises BrokerError when the broker positions cannot be read."""
        now = now or self.clock()
        held: dict[str, int] = {}
        cost: dict[str, Decimal] = {}
        contracts: dict[str, ContractRef | Instrument] = {}
        mult: dict[str, Decimal] = {}
        for p in self.store.positions():
            if p.quantity > 0:
                key = self._key_of(p.symbol, p.asset_class, p.contract_key)
                held[key] = held.get(key, 0) + p.quantity
                if p.avg_price:
                    cost[key] = max(cost.get(key, Decimal(0)), Decimal(p.avg_price))
                stored = _contract_from(p.contract)
                contracts.setdefault(
                    key, stored or Instrument(asset_class=p.asset_class, symbol=p.symbol)
                )
                mult.setdefault(key, stored.multiplier if stored else Decimal(1))
        broker_held: dict[str, int] = {}
        for bp in self.broker.positions():
            key = bp.contract.contract_key
            broker_held[key] = broker_held.get(key, 0) + bp.quantity
            if bp.avg_cost:
                cost[key] = max(cost.get(key, Decimal(0)), bp.avg_cost)
            contracts[key] = bp.contract
            mult[key] = bp.contract.multiplier
        per: dict[str, Decimal] = {}
        for key in set(held) | set(broker_held):
            qty = max(held.get(key, 0), abs(broker_held.get(key, 0)))
            if qty == 0:
                continue
            per[key] = self._mark(contracts[key], cost.get(key), now) * qty * mult[key]
        # Every entry or add that is not terminal may be live at the broker, whatever our view of
        # its order rows (recorded, ack lost, held PreSubmitted): its full intended quantity counts,
        # less what has already been applied to the ledger (counted above). Review M2.
        for intent in self.store.intents(UNRESOLVED_STATES | {IntentState.WORKING}):
            if intent.action not in (Action.OPEN, Action.ADD) or intent.order_ref == exclude_ref:
                continue
            price = _dec(intent.limit_price)
            if price is None:
                continue
            left = intent.quantity - self.store.filled_quantity(intent.order_ref)
            if left > 0:
                stored = _contract_from(intent.contract)
                key = stored.contract_key if stored else self._key_of(
                    intent.symbol, self.store.position(intent.idea_id).asset_class, None
                )
                m = stored.multiplier if stored else Decimal(1)
                per[key] = per.get(key, Decimal(0)) + price * left * m
        return per.get(contract.contract_key, Decimal(0)), sum(per.values(), Decimal(0))

    def _resolve_contract(self, instrument: Instrument) -> tuple[ContractRef | None, str | None]:
        try:
            return self.broker.resolve(instrument), None
        except BrokerError:
            return None, "CONTRACT_UNRESOLVED"

    def _open_position(self, idea_id: str | None) -> LedgerPosition | None:
        pos = self.store.position(idea_id) if idea_id else None
        return pos if pos is not None and pos.status == "OPEN" and pos.quantity > 0 else None

    @staticmethod
    def _as_position(pos: LedgerPosition) -> Position:
        return Position(
            idea_id=pos.idea_id,
            symbol=pos.symbol,
            asset_class=pos.asset_class,
            side=pos.position_side,
            quantity=pos.quantity,
            stop_price=pos.stop_price,
            target_price=pos.target_price,
        )

    def _new_intent(
        self, source, action, gate, ref, account, idea_id, now, *, contract=None, **fields
    ) -> Intent:
        assert action.instrument is not None
        if contract is not None:
            fields.update(contract_key=contract.contract_key, contract=contract.model_dump_json())
        if gate.plan is not None:
            fields.setdefault("plan", gate.plan.model_dump_json())
        return Intent(
            order_ref=ref,
            source_id=source.source_id,
            revision=source.revision,
            action_id=action.action_id,
            action=action.action,
            idea_id=idea_id,
            symbol=action.instrument.symbol,
            gate_status=gate.status,
            gate_reasons=list(gate.reasons),
            account=account,
            state=IntentState.RECORDED,
            source_published_at=source.published_at,
            entry_reference=action.entry_reference,
            created_at=now,
            updated_at=now,
            **fields,
        )

    def _record(
        self,
        intent: Intent,
        orders: list[OrderIntent],
        ledger: LedgerPosition | None = None,
        *,
        role: Role = Role.ENTRY,
    ) -> None:
        """Write-ahead: the intent, every order it will place and (for an OPEN) the pending ledger
        row
        are committed in one transaction before the broker is called."""
        with self.store.tx() as c:
            self.store.insert_intent(c, intent)
            if ledger is not None:
                self.store.insert_position(c, ledger)
            for o in orders:
                if o.parent_ref is None:
                    r = role
                elif o.order_ref == backstop_ref(o.parent_ref):
                    r = Role.BACKSTOP
                elif o.condition is not None:
                    r = Role.STOP if o.order_ref == stop_ref(o.parent_ref) else Role.TARGET
                else:
                    r = Role.STOP if o.order_type == OrderType.STP else Role.TARGET
                self.store.insert_order(
                    c,
                    OrderRow(
                        order_ref=o.order_ref,
                        intent_ref=intent.order_ref,
                        idea_id=intent.idea_id,
                        role=r,
                        parent_ref=o.parent_ref,
                        symbol=o.contract.symbol,
                        contract_key=o.contract.contract_key,
                        side=o.side.value,
                        quantity=o.quantity,
                        order_type=o.order_type.value,
                        limit_price=str(o.limit_price) if o.limit_price else None,
                        stop_price=(
                            str(o.stop_price) if o.stop_price
                            else str(o.condition.trigger_price) if o.condition else None
                        ),
                        status="Recorded",
                        updated_at=intent.created_at,
                        condition=o.condition.model_dump_json() if o.condition else None,
                    ),
                )
            self.store.log(
                intent.created_at,
                "INTENT_RECORDED",
                order_ref=intent.order_ref,
                idea_id=intent.idea_id,
                c=c,
                action=intent.action.value,
                contract=intent.contract_key,
                side=intent.side,
                quantity=intent.quantity,
                limit=intent.limit_price,
                gate=intent.gate_reasons,
                orders=[o.order_ref for o in orders],
            )

    def _refuse(
        self, source, action, gate, ref, account, reasons, now, *, idea_id=None
    ) -> ExecutionOutcome:
        idea = idea_id or action.idea_reference or f"{source.source_id}:{action.action_id}"
        intent = self._new_intent(source, action, gate, ref, account, idea, now, quantity=0)
        intent = intent.model_copy(update={"state": IntentState.REFUSED, "reasons": list(reasons)})
        with self.store.tx() as c:
            self.store.insert_intent(c, intent)
            self.store.log(
                now,
                "REFUSED",
                order_ref=ref,
                idea_id=idea,
                c=c,
                reasons=reasons,
                detail="execution precondition failed; nothing submitted",
            )
        return self._outcome(ref)

    def _refresh_orders(
        self, open_orders: list[BrokerOrder], now: datetime, completed: list[BrokerOrder] = ()
    ) -> None:
        """Bring our order rows and working intents up to the broker's view. An order that left the
        working set takes its final state from its own completed-orders row (or, for a full fill,
        its own executions); with neither it is UNKNOWN, never assumed cancelled or filled."""
        open_by_ref = {o.order_ref: o for o in open_orders}
        done_by_ref = {o.order_ref: o for o in completed}
        live = {"Recorded", "Unknown"} | {s.value for s in WORKING_STATUSES}
        intents = {i.order_ref: i for i in self.store.intents()}
        for row in self.store.orders():
            intent = intents.get(row.intent_ref)
            if intent is None or intent.state in UNRESOLVED_STATES:
                continue  # unknown outcome: only _resolve may decide
            o = open_by_ref.get(row.order_ref)
            if o is not None:
                if o.status.value != row.status or o.quantity != row.quantity:
                    self.store.update_order(
                        row.order_ref, now, status=o.status.value, quantity=o.quantity
                    )
            elif row.status in live:
                done = done_by_ref.get(row.order_ref)
                if done is not None:
                    final = done.status.value
                elif row.filled_quantity >= row.quantity > 0:
                    final = OrderStatus.FILLED.value
                else:
                    final = "Unknown"
                if final != row.status:
                    self.store.update_order(row.order_ref, now, status=final)
        for intent in self.store.intents(frozenset({IntentState.WORKING})):
            entry = self.store.order(intent.order_ref)
            filled = self.store.filled_quantity(intent.order_ref)
            o = open_by_ref.get(intent.order_ref) or done_by_ref.get(intent.order_ref)
            if o is not None:
                state = _intent_state(o.status, max(filled, o.filled_quantity), intent.quantity)
            elif filled >= intent.quantity:
                state = IntentState.FILLED
            else:
                self._entry_state_unknown(
                    intent,
                    f"left the working orders with {filled} of {intent.quantity} filled and no "
                    "completed-orders row",
                )
                continue
            if state != intent.state:
                self.store.set_state(
                    intent.order_ref,
                    state,
                    now,
                    broker_status=o.status.value if o else entry.status,
                )
                self.store.log(
                    now,
                    f"INTENT_{state.value}",
                    order_ref=intent.order_ref,
                    idea_id=intent.idea_id,
                    filled=filled,
                )
            if (
                state in (IntentState.CANCELLED, IntentState.REJECTED)
                and intent.action == Action.OPEN
            ):
                pos = self.store.position(intent.idea_id)
                if pos is not None and pos.status == "PENDING" and pos.quantity == 0:
                    self.store.update_position(intent.idea_id, now, status="NOT_FILLED")

    def _try(self, call, event: str, idea_id: str, order_ref: str, **detail) -> bool:
        try:
            call()
        except OrderNotFound as exc:
            self.store.log(
                self.clock(),
                f"{event}_SKIPPED",
                order_ref=order_ref,
                idea_id=idea_id,
                error=str(exc),
            )
            return False
        except BrokerError as exc:
            self.store.log(
                self.clock(),
                f"{event}_FAILED",
                order_ref=order_ref,
                idea_id=idea_id,
                error=str(exc),
            )
            return False
        self.store.log(self.clock(), event, order_ref=order_ref, idea_id=idea_id, **detail)
        return True

    def _outcome(self, ref: str, *, duplicate: bool = False) -> ExecutionOutcome:
        intent = self.store.intent(ref)
        assert intent is not None
        fills = self.store.fills(ref)
        qty = sum(f["quantity"] for f in fills)
        avg = None
        if qty:
            avg = str(
                (sum(Decimal(f["price"]) * f["quantity"] for f in fills) / qty).quantize(
                    Decimal("0.0001")
                )
            )
        return ExecutionOutcome(
            order_ref=ref,
            source_id=intent.source_id,
            action_id=intent.action_id,
            action=intent.action,
            idea_id=intent.idea_id,
            state=intent.state,
            filled_quantity=qty,
            avg_fill_price=avg,
            protection=self._protection(intent.idea_id),
            duplicate=duplicate,
            gate_reasons=list(intent.gate_reasons),
            reasons=list(intent.reasons),
        )
