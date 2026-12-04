"""The runtime service: source -> interpretation -> mapping -> gateway -> broker -> reconciliation.

One cycle (``run_once``):

1. Halt switch: read and, on a change, journal and notify. While it is engaged the coordinator
   refuses every submit or amendment (intents end HALTED), cancels working entries and still
   sizes protective orders; posts are still read and journaled.
2. Broker probe: account and open orders must be readable, otherwise nothing is consumed from the
   source this cycle (a signal is never burned on a broker outage) and the broker backs off.
3. Source poll. For each new post, in order: ``TklInterpreter.interpret`` ->
   ``group_linked_actions``
   -> ``MappingPolicy.apply`` (unmapped, unapproved or unresolved families are marked for HOLD;
   a supported one gets its execution instrument) -> the broker's quotes (a ``MappedQuote`` with
   both legs for a mapped family) ->
   ``BrokerEventReplay.process`` (``recover()`` first, then ``gate_source`` / ``gate_action`` and
   the ``ExecutionCoordinator``) -> ``interpreter.observe`` -> one journal transaction (signal,
   actions, held-signal exceptions, interpreter context) -> ``source.commit(post)``. A failure stops
   the cycle before the cursor moves past the failing post.
4. Reconciliation (read-only), verification of operator settlements, alerts and notifications, a
   broker snapshot and the heartbeat.

Before step 3, queued operator requests are applied (``runtime.operator_apply``; they only record
what a human established at the broker). Broker session policy (``docs/OPERATIONS.md``): any failed
probe marks the session lost (BROKER_RECONNECT_PENDING blocks every OPEN and ADD, protection becomes
UNKNOWN); reconnection is retried on the bounded broker backoff, re-running the adapter's identity
checks; a session under another account identity locks the service out of the broker and engages
the halt; otherwise a full sync and a reconciliation with nothing unexplained must succeed before
the block lifts, and what changed at the broker meanwhile is reported.

Shadow mode (``mode = "shadow"``, docs/RUNTIME.md) runs the same cycle on a ``ShadowBroker``:
every order, fill and position is simulated, quotes are real and read-only. The service stamps the
broker's time anchor at each cycle and each decision, refreshes the quotes of held contracts every
cycle (simulated stops see the real market), and journals the quote evidence of every decision
and every simulated fill (``SHADOW_DECISION_QUOTES``, ``SHADOW_SIMULATED_FILL``).

The service decides nothing itself. Every order comes from an action the gateway approved through
the replay path; the mapping policy can only add a HOLD reason.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from pydantic import ValidationError

from tradingbot.event_models import ParsedPost
from tradingbot.execution import settlement
from tradingbot.execution.broker import (
    Broker,
    BrokerEnvironment,
    BrokerError,
    BrokerIdentityError,
    ContractRef,
    QuoteQuality,
    broker_connected,
    broker_environment,
    reference_quote,
    session_identity,
)
from tradingbot.execution.coordinator import (
    BROKER_RECONNECT_PENDING,
    BROKER_STATE_UNKNOWN,
    ENTRY_STATE_UNKNOWN,
    EXIT_NOT_NETTED,
    EXIT_WHILE_ENTRY_UNKNOWN,
    EXIT_WITHOUT_QUOTE,
    OPERATOR_SETTLEMENT_UNVERIFIED,
    PROTECTION_UNVERIFIED,
    SETTLED_INTENT_CONTRADICTED,
    SETTLEMENT_DIFFERS_FROM_BROKER,
    UNKNOWN_OUTCOME_BEYOND_LOOKUP_HORIZON,
    UNKNOWN_OUTCOME_ENTRY_NOT_RESENT,
    ExecutionConfig,
    ExecutionCoordinator,
)
from tradingbot.execution.coordinator import (
    UNPROTECTED_POSITION as EXEC_UNPROTECTED,
)
from tradingbot.execution.reconcile import DiscrepancyKind, ReconciliationReport
from tradingbot.execution.replay import BrokerEventReplay
from tradingbot.execution.shadow_broker import FILL_LABEL, ShadowBroker
from tradingbot.execution.sim_broker import SimBroker
from tradingbot.execution.store import LEDGER_REVERSAL, UNRESOLVED_STATES, IntentState
from tradingbot.models import Action, ExecutionPlan, Instrument, LegQuote, MappedQuote, Quote
from tradingbot.runtime import notify as N
from tradingbot.runtime import operator_lines as OL
from tradingbot.runtime import paper as P
from tradingbot.runtime import vocab_review
from tradingbot.runtime.alerts import Alerter
from tradingbot.runtime.config import (
    DELIVERY_FORMAT,
    OPERATOR_REVIEW_LOG_REFUSED_TEXT,
    ConfigError,
    RuntimeConfig,
)
from tradingbot.runtime.instruction_terms import (
    _MONTH_NAMES,
    MONTH_YEAR_RE,
    NUMERIC_MONTH_RE,
    extract_terms,
)
from tradingbot.runtime.mapping import (
    AnchorLexicon,
    FamilyMapping,
    MappingDecision,
    MappingPolicy,
)
from tradingbot.runtime.notify import Notifier
from tradingbot.runtime.operator_actions import OperatorQueue, OperatorQueueUnavailable
from tradingbot.runtime.operator_apply import (
    CONNECTED,
    DISCONNECTED,
    LOCKED_OUT,
    SESSION_KEY,
    apply_pending,
    session_state,
)
from tradingbot.runtime.sources import ReplayFileSource, SourceAdapter, SourceError
from tradingbot.runtime.store import RuntimeStore, write_json_atomic
from tradingbot.runtime.vocab_review import (
    CANDIDATE_KEY,
    CANDIDATE_RUN_MARKER,
    CandidateLexiconRefused,
    PrivatePathError,
    ReviewLog,
    review_record,
)
from tradingbot.source_events import Provenance, SourcePost
from tradingbot.tkl_interpreter import (
    ConfirmedIdea,
    LexiconExtension,
    TklInterpreter,
    group_linked_actions,
)
from tradingbot.validator import in_roll_window

# Outcomes that mean "this signal was not traded as instructed": each becomes an exception record.
HELD_STATUSES = frozenset(
    {"HOLD", "BLOCK", "REFUSED", "HALTED", "UNRESOLVED", "EXCEPTION", "REJECTED"}
)
COMPONENTS = ("source", "broker", "pipeline")
# A follower position in a futures contract inside its configured roll window (multi-asset).
ROLL_DUE = N.ROLL_DUE
# [interpreter] follow_confirmed_positions: one alert per bot-held lot of a stated-closed idea that a
# past-tense exit report named (docs/RUNTIME.md, "Confirmed positions"; docs/OPERATIONS.md).
EXIT_REPORT_ALERT_PREFIX = "EXIT_REPORTED_HELD:"
EXIT_REPORT_ALERT_TITLE = "Publisher reported an exit; the ledger still holds the lot"
# The recorded exit reports, per bot-held idea, written in the same transaction as the post's signal
# (so a failure or a crash after it never loses one): the per-cycle check opens, refreshes and
# resolves the alert from this state alone. Absent until the first report with the switch on.
EXIT_REPORTS_KEY = "exit_reports_of_held_lots"
# One journal row per recorded report (never per cycle, never for a duplicate delivery).
EXIT_REPORT_RECORDED = "EXIT_REPORT_RECORDED"
# The alerts while the per-cycle check itself keeps failing, each journaled at its first failure and at
# its recovery only: one per failing lot (EXIT_REPORT_CHECK_LOT_PREFIX + idea id), so a lot that starts
# failing while another already fails is notified and journaled at once; one for a failure of the
# check as a whole (EXIT_REPORT_CHECK_KEY); one for a failure of its shared resolution step.
EXIT_REPORT_CHECK_PREFIX = "EXIT_REPORT_CHECK:"
EXIT_REPORT_CHECK_KEY = "EXIT_REPORT_CHECK:FAILED"
EXIT_REPORT_CHECK_LOT_PREFIX = "EXIT_REPORT_CHECK:FAILED:"
EXIT_REPORT_CHECK_RESOLVING_KEY = "EXIT_REPORT_CHECK:RESOLVING"
RESYNCING = "RESYNCING"
# The alert kind each open execution exception raises (anything else: EXECUTION_EXCEPTION).
EXCEPTION_ALERT_KIND = {
    LEDGER_REVERSAL: N.REVERSAL,
    EXIT_NOT_NETTED: N.EXIT_REFUSED,
    EXIT_WITHOUT_QUOTE: N.EXIT_REFUSED,
    UNKNOWN_OUTCOME_ENTRY_NOT_RESENT: N.ENTRY_UNKNOWN_OUTCOME,
    UNKNOWN_OUTCOME_BEYOND_LOOKUP_HORIZON: N.ENTRY_UNKNOWN_OUTCOME,
    ENTRY_STATE_UNKNOWN: N.ENTRY_UNKNOWN_OUTCOME,
    OPERATOR_SETTLEMENT_UNVERIFIED: N.SETTLEMENT_UNVERIFIED,
    SETTLED_INTENT_CONTRADICTED: N.SETTLEMENT_CONTRADICTED,
    SETTLEMENT_DIFFERS_FROM_BROKER: N.SETTLEMENT_DIFFERS,
    EXIT_WHILE_ENTRY_UNKNOWN: N.EXIT_WHILE_ENTRY_UNKNOWN,
    P.WORKING_WHILE_FLAT: N.PAPER_WORKING_ORDER_WHILE_FLAT,  # paper mode only
}
# Paper mode's reconciliation rule (runtime.paper.working_while_flat): the kind it opens.
WORKING_WHILE_FLAT = P.WORKING_WHILE_FLAT
# Paper mode: the runtime store's key for a durable record of what was sent left unwritten.
PAPER_RECORD_KEY = "paper_record_unwritten"
# Alerted under their own keys (unprotected position, broker state), not as EXC:<id>.
SEPARATELY_ALERTED = frozenset(
    {"UNPROTECTED_POSITION", PROTECTION_UNVERIFIED, BROKER_STATE_UNKNOWN, BROKER_RECONNECT_PENDING}
)
# Held signals of these kinds for an exit or amendment are alerted as refused exits.
REFUSED_SIGNAL_KINDS = frozenset({"SIGNAL_REFUSED", "SIGNAL_REJECTED", "SIGNAL_HOLD", "SIGNAL_BLOCK"})
# A delivery session only (step 5): each refused exit's class and title, fixed when it is first
# seen (exception id -> its held-family title, or the mark of a family not held, told once). A
# refusal whose family the session cannot tell (DLV7, ``_exception_family``) is never stored: it
# keeps the common title and is re-sent, and a stored mark is not honoured for it.
EXIT_REFUSED_CLASSIFIED_KEY = "exit_refusals_classified"
EXIT_REFUSED_NOT_HELD_MARK = "NOT_HELD"
# Why a refused exit's family is UNRESOLVED (DLV7): the session cannot say no held share is at
# stake, so the refusal is never told once as not held.
EXIT_FAMILY_NOTHING_RECORDED = "NOTHING_RECORDED"
EXIT_FAMILY_NOT_CARRIED = "FAMILY_NOT_CARRIED"
EXIT_FAMILY_NAMES_A_CARRIED_FAMILY = "ASSET_NAMES_A_CARRIED_FAMILY"
EXIT_FAMILY_NAMES_UNREADABLE = "NAMES_UNREADABLE"
EXIT_FAMILY_HELD_TERMS_UNREADABLE = "HELD_TERMS_UNREADABLE"  # DLV8 (R1)
EXIT_FAMILY_OPENING_WORKING = "OPENING_WORKING"  # DLV9 (the delivery reviewer's 3(a))
EXIT_FAMILY_OPENING_FILL_UNAPPLIED = "OPENING_FILL_UNAPPLIED"  # DLV10 (the reviewer's C2)
# DLV9 and DLV10: while one of these is the only reason, a class stored before is kept (step 5).
_KEEPS_A_STORED_CLASS = frozenset({None, EXIT_FAMILY_OPENING_WORKING,
                                   EXIT_FAMILY_OPENING_FILL_UNAPPLIED})
# DLV9: the coordinator's states of an opening or add that may still fill: written ahead and not
# yet known sent, of unknown outcome, or acknowledged and working (a fill the coordinator has not
# yet read and applied included: it leaves WORKING only when the coordinator records the end).
_OPENING_MAY_FILL = frozenset({IntentState.RECORDED, IntentState.UNRESOLVED, IntentState.WORKING})
# The journal's mapping family is also recorded when nothing matched: the asset looked up, with
# this reason (runtime.mapping, MappingPolicy._resolve). Such an action is placed in no family.
_NOT_MAPPED_REASON = "SOURCE_ASSET_NOT_MAPPED"
# Journal events that describe something adopted from the broker after a reconnect.
ADOPTED_EVENTS = frozenset(
    {"FILL", "INTENT_FILLED", "INTENT_CANCELLED", "INTENT_REJECTED", "ADOPTED_FROM_BROKER",
     "ENTRY_STATE_UNKNOWN", "ENTRY_REMAINDER_CANCELLED", "PROTECTIVE_CANCELLED", LEDGER_REVERSAL,
     "UNPROTECTED_POSITION"}
)
SHADOW_CANDIDATE_REFUSED = ("a candidate lexicon may not run in shadow mode: an experimental "
                            "vocabulary runs only in an offline mock replay on a throwaway state "
                            "directory, and a shadow run reads a real broker session")
# Bounds the arithmetic only; max_backoff_seconds still bounds the wait itself.
MAX_BACKOFF_EXPONENT = 32
# An operator file's lines never read, unacknowledged: one raised alert per file under this prefix
# (raised by the operator's own step, ``RuntimeService._operator_notices``; never under "PAPER:",
# which the paper step sweeps).
OPERATOR_NEVER_READ_PREFIX = "OPERATOR_LINES_NEVER_READ:"
# The conditions a source names itself (``alert_conditions``), alerted under this prefix, and its
# one-off events (``alert_events``), notified once under ``EVENT:`` + this prefix. Only the
# collector's delivery file names any (runtime.sources.DeliveryFileSource); no other source class
# has either method or ``alert_events_written`` (tests/test_dlv_shared.py, test_only_the_delivery_
# source_has_the_services_delivery_hooks: OperatorLineSource included), so for every other source
# and mode nothing is raised, notified or resolved.
SOURCE_CONDITION_PREFIX = "SOURCE_CONDITION:"
FAILURE_KIND = {
    "source": N.SOURCE_FAILURE,
    "broker": N.BROKER_FAILURE,
    "pipeline": N.PIPELINE_FAILURE,
}


def execution_config(config: RuntimeConfig, broker=None) -> ExecutionConfig:
    """The coordinator's settings from the runtime config (service and operator CLI alike). Paper
    mode adds the bounded exit mode of the paper experiments (``runtime.paper``; the experiment the
    paper binding ``broker`` serves: paper-portfolio-1's protection is good-till-cancelled)."""
    paper = config.mode == P.PAPER_MODE
    return ExecutionConfig(
        **((P.execution_overrides(broker) if broker is not None else P.EXECUTION_OVERRIDES)
           if paper else {}),
        halt_file=config.paths.halt_file,
        expected_account=config.execution.expected_account,
        max_submit_attempts=config.execution.max_submit_attempts,
        stuck_after_seconds=config.service.stuck_after_seconds,
        settle_seconds=config.execution.settle_seconds,
        exit_no_trace_lookups=config.execution.exit_no_trace_lookups,
        max_intent_age_seconds=config.execution.max_intent_age_seconds,
        max_exit_intent_age_seconds=config.execution.max_exit_intent_age_seconds,
        lookup_horizon_seconds=config.execution.lookup_horizon_seconds,
        confirm_attempts=config.execution.confirm_attempts,
        confirm_wait_seconds=config.execution.confirm_wait_seconds,
    )


def in_activity_window(window: str | None, now: datetime) -> bool:
    """``HH:MM-HH:MM`` UTC, Monday to Friday; None means always."""
    if window is None:
        return True
    if now.astimezone(UTC).weekday() >= 5:
        return False
    start, end = window.split("-")
    hm = now.astimezone(UTC).strftime("%H:%M")
    return start <= hm < end if start <= end else (hm >= start or hm < end)


@dataclass
class Health:
    last_success_at: str | None = None
    last_error: str | None = None
    last_error_at: str | None = None
    consecutive_failures: int = 0
    next_attempt_at: str | None = None  # set only while backing off after a failure

    def due(self, now: datetime) -> bool:
        return self.next_attempt_at is None or now >= datetime.fromisoformat(self.next_attempt_at)


@dataclass
class CycleReport:
    started_at: datetime
    halted: bool = False
    skipped: str | None = None
    polled: bool = False
    posts_processed: int = 0
    duplicates: int = 0
    held_actions: int = 0
    faults: list[str] = field(default_factory=list)
    reconciliation_clean: bool | None = None
    unexplained: list[str] = field(default_factory=list)


class _StampingReplay(BrokerEventReplay):
    """BrokerEventReplay that records when the gateway decided each action (no behaviour change)."""

    def __init__(self, db_path, coordinator, clock):
        super().__init__(db_path, coordinator)
        self._clock = clock
        self.gate_stamps: dict[str, datetime] = {}

    def _simulate(self, source, a, quotes, ideas, now):
        out = super()._simulate(source, a, quotes, ideas, now)
        self.gate_stamps[a.action_id] = self._clock()
        return out


# THE CLOSE FIX (paper mode; the owner's decision of 2 December 2026, DECIDED 82): the actions that
# are not openings. Each reaches the core only after the gateway approved it; an opening (OPEN, and
# ADD, which also adds exposure) keeps the decision's reference time, its clamp and its deadline.
_NOT_OPENINGS = frozenset({Action.CLOSE, Action.REDUCE, Action.MODIFY})


class _PaperCoordinator(ExecutionCoordinator):
    """The execution core, unchanged, as paper mode runs it, with THE CLOSE FIX (the review of
    e797369, section 4): every read in a decision is stamped no later than the decision's
    reference time, while the core judges an exit's quote against the clock after its read, so
    a quote fresh at its observation looked older by the decision's elapsed time and every
    publisher close was refused with the session's production stream timings. ``execute`` is
    called only for an action the gateway approved (``BrokerEventReplay._execute_group``); for an
    action that is not an opening, the binding's reference time is refreshed immediately before
    the core executes it and at every read of that execution
    (``IndexExitPaperBroker.refreshed_reference_time``), then set back. No limit is changed."""

    # The non-opening action the core is executing, kept for the first session's evidence only
    # (``runtime.paper.close_read_evidence`` names a close's read after this action's idea; the
    # review's round 6). The core never reads it; None outside such an execution.
    paper_action = None

    def execute(self, source, action, gate, *, now=None):
        if action.action not in _NOT_OPENINGS:
            return super().execute(source, action, gate, now=now)
        with self.broker.refreshed_reference_time():
            self.paper_action = action
            try:
                return super().execute(source, action, gate, now=now)
            finally:
                self.paper_action = None

    def _usable_quote(self, contract, now):
        """The core's own check, unchanged: what it returns is returned as it is, WHATEVER the
        evidence does (the review's round 6: any exception of the delegate is swallowed and noted
        as an evidence problem, never seen by the core). Only then the first session's evidence
        of a quote that passed (the review's C10): handed to
        ``runtime.paper.close_read_evidence``, which returns at once for every binding but
        paper-portfolio-1's."""
        out = super()._usable_quote(contract, now)
        try:
            P.close_read_evidence(self, out, now)
        except Exception as exc:  # noqa: BLE001 - evidence only: nothing the core can see
            try:
                P.evidence_problem(self, exc)
            except Exception:  # noqa: BLE001, S110 - not even the note may reach the core
                pass
        return out


def _row_outcome(intent, filled: int) -> tuple[str, list[str], dict] | None:
    """The journal status and reasons a WORKING row takes from its intent's terminal state (None
    while it is not terminal), and any detail for the event."""
    if intent.state == IntentState.FILLED:
        return "EXECUTED", ["BROKER_FILLED", *intent.reasons], {}
    if intent.state == IntentState.CANCELLED and filled:
        # Part filled, the rest cancelled: the row shows the fill; why the remainder went is in
        # the event (its reasons may say UNFILLED, which the fill contradicts).
        return ("EXECUTED", ["BROKER_CANCELLED", "ENTRY_REMAINDER_CANCELLED"],
                {"remainder_reasons": list(intent.reasons)})
    if intent.state in (IntentState.CANCELLED, IntentState.REJECTED):
        return intent.state.value, [f"BROKER_{intent.state.value}", *intent.reasons], {}
    return None


def _safe_error(exc: BaseException) -> str:
    """Typed source and broker errors carry sanitized messages; anything else may echo input (for
    example a validation error quoting post text), so only its type is kept."""
    if isinstance(exc, (SourceError, BrokerError)):
        return f"{type(exc).__name__}: {exc}"[:300]
    return type(exc).__name__


def _line_numbers(numbers: list[int]) -> str:
    return ", ".join(str(n) for n in numbers)


def _old_file_unread(detail: dict) -> str:
    """The new-file alert's word on the old file's unread lines, from the new file's first record
    (nothing for a file without one: as before). Line numbers only, never their text."""
    unread = detail.get("old_unread")
    if unread == OL.UNKNOWN:
        return (f"; whether its {detail.get('old_last_line')} line(s) were read is NOT KNOWN (no "
                "runtime store when the new file was started)")
    if unread:
        return (f"; {len(unread)} of its {detail.get('old_last_line')} line(s) were NEVER READ "
                f"(line(s) {_line_numbers(unread)})")
    return ""


def _never_read_message(detail: dict) -> str:
    """The alert of an operator file started over lines the service never read: their numbers,
    never their text, and what the owner does."""
    unread, old = detail["unread"], detail.get("old_file")
    if unread == OL.UNKNOWN:
        what = (f"whether the {detail['old_last_line']} line(s) of the old operator file {old} "
                "were read is not known: no runtime store said what was read when the new file "
                f"{detail['file']} was started ({detail['started_at']})")
    else:
        what = (f"{len(unread)} line(s) of the old operator file {old} were never read by the "
                f"service and never will be: line(s) {_line_numbers(unread)} of its "
                f"{detail['old_last_line']}; the new file {detail['file']} was started over them "
                f"({detail['started_at']}, --new-file --force)")
    return (f"{what}. Nothing of them was acted on. If an instruction among them still stands, "
            "write it again with scripts/paper_operator_line.py; then acknowledge: "
            "scripts/paper_operator_line.py --config <config> --acknowledge-unread. Until then "
            "this alert stays open and repeats on the session's schedule (docs/RUNTIME.md, paper "
            "mode)")



def load_lexicons(path, *, allow_candidate: bool = False, raw: bytes | None = None,
                  ) -> tuple[LexiconExtension, AnchorLexicon]:
    """``read_lexicons``, with a refusal reported as a ``ConfigError`` that carries only the
    error type, the field paths and the count, never an input value: a refused lexicon's words
    never reach stderr, a log or an alert (review S6)."""
    try:
        return read_lexicons(path, allow_candidate=allow_candidate, raw=raw)
    except ValidationError as exc:
        errors = exc.errors()
        anchor = exc.title == AnchorLexicon.__name__
        model = AnchorLexicon if anchor else LexiconExtension
        locs = sorted({("entry_anchor." if anchor else "") + _schema_path(model, e)
                       for e in errors})
        raise ConfigError(f"the private lexicon {path} is refused by its validators: "
                          f"{len(errors)} error(s) of type {type(exc).__name__} at "
                          f"{', '.join(locs) or '-'}; open it on the owner's review page or "
                          "check it by hand") from None
    except json.JSONDecodeError as exc:
        raise ConfigError(f"the private lexicon {path} is not valid JSON (line {exc.lineno}, "
                          f"column {exc.colno})") from None
    except (TypeError, AttributeError) as exc:
        raise ConfigError(f"the private lexicon {path} is not a JSON object "
                          f"({type(exc).__name__})") from None


UNKNOWN_KEY = "<unknown key>"


def _schema_path(model, error: dict) -> str:
    """A validation error's field path built only from names the schema declares (review S6): a
    key name in a private file can itself be a private word, so an unknown key (``extra_forbidden``
    or any segment that is not a declared field, such as a family name under ``family_aliases``)
    is reported as ``<unknown key>``; list indexes are dropped."""
    out = []
    for depth, seg in enumerate(error.get("loc") or ()):
        if isinstance(seg, int):
            continue
        known = depth == 0 and seg in model.model_fields and error.get("type") != "extra_forbidden"
        out.append(seg if known else UNKNOWN_KEY)
    return ".".join(out) or "-"


def read_lexicons(path, *, allow_candidate: bool = False, raw: bytes | None = None,
                  ) -> tuple[LexiconExtension, AnchorLexicon]:
    """The private lexicon extension: the interpreter's patterns, and its optional
    ``entry_anchor`` section (present-market markers and family aliases), which only the mapping
    policy reads. The interpreter never sees that section.

    A CANDIDATE lexicon (the owner's experimental proposals, marked with ``CANDIDATE_KEY`` by
    ``vocab_review.write_candidate``) is refused unless ``allow_candidate`` (an offline replay's
    explicit opt-in): proposals never silently change production eligibility. ``raw``: the
    file's bytes as the caller already read them (paper mode hashes the bytes it parses)."""
    if raw is None:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    else:
        raw = json.loads(raw.decode("utf-8"))
    if isinstance(raw, dict) and CANDIDATE_KEY in raw:
        if not allow_candidate:
            raise CandidateLexiconRefused(
                f"the lexicon {path} is a CANDIDATE lexicon (unapproved vocabulary proposals); "
                "the production lexicon changes only through the owner's batch approval. Only an "
                "offline replay may load a candidate, with --allow-candidate-lexicon")
        raw.pop(CANDIDATE_KEY)
    section = raw.pop("entry_anchor", None) or {}
    anchor = AnchorLexicon.model_validate(section)
    return LexiconExtension.model_validate(raw), anchor

class RuntimeService:
    def __init__(
        self,
        config: RuntimeConfig,
        *,
        source: SourceAdapter,
        broker: Broker,
        notifier: Notifier | None = None,
        clock: Callable[[], datetime] | None = None,
        store: RuntimeStore | None = None,
        allow_what_if_mapping: bool = False,
        allow_candidate_lexicon: bool = False,
    ):
        if config.mode not in ("mock", "shadow", P.PAPER_MODE):
            raise ValueError("only mock mode or shadow mode may run, or paper mode on the one "
                             "named paper experiment")
        if config.mode == P.PAPER_MODE:
            # Runtime-to-paper (DECIDED 72; the owner's decision): the one named experiment's
            # binding, a local replay file, the committed mapping; nothing else.
            problem = P.service_problem(broker=broker, source=source,
                                        allow_what_if_mapping=allow_what_if_mapping,
                                        allow_candidate_lexicon=allow_candidate_lexicon,
                                        instructions=P.instructions(config))
            if problem:
                raise ValueError(problem)
        # Every other mode: never the paper binding nor a broker declaring PAPER or LIVE, so a
        # what-if allowance in mock mode can never reach a paper session (the owner's decision).
        problem = P.order_capable_problem(config.mode, broker)
        if problem:
            raise ValueError(problem)
        # Paper mode: the replay file is the user's own, not readable by others; its digest at start
        replay_sha256 = (P.replay_file_sha256(config.source.file) if config.mode == P.PAPER_MODE
                         else None)
        if config.mode == "shadow" and not (
                isinstance(broker, ShadowBroker)
                and broker_environment(broker) is BrokerEnvironment.SIM):
            raise ValueError("shadow mode runs on the ShadowBroker only (simulated fills, "
                             "read-only quotes)")
        if allow_what_if_mapping and not isinstance(source, ReplayFileSource):
            # A what-if mapping is an offline analysis aid: never with a live source.
            raise ValueError("a what-if mapping may only be used with a replay-file source")
        if allow_candidate_lexicon and config.mode == "shadow":
            # An experimental vocabulary runs only in an offline replay on a throwaway state
            # directory; a shadow run reads a real (read-only) broker session.
            raise ConfigError(SHADOW_CANDIDATE_REFUSED)
        if allow_candidate_lexicon and not isinstance(source, ReplayFileSource):
            # A candidate lexicon is an experiment: never with a live source.
            raise ConfigError("a candidate lexicon may only be used with a replay-file source")
        _check_candidate_state_dir(config, allow_candidate_lexicon)
        self.config = config
        # The owner's PRIVATE vocabulary review log (default off). Refused at start inside the
        # repository or a git work tree, or when others may read it.
        self.review_log: ReviewLog | None = None
        if self.operator and config.interpreter.review_log_path is not None:
            # KEPT APART: an operator line is never vocabulary evidence (a config built in code
            # skips the config check: refused here too, before the log is opened)
            raise ConfigError(OPERATOR_REVIEW_LOG_REFUSED_TEXT)
        if config.interpreter.review_log_path is not None:
            try:
                self.review_log = ReviewLog(config.interpreter.review_log_path)
            except PrivatePathError as exc:
                raise ConfigError(str(exc)) from None
        self.clock = clock or (lambda: datetime.now(UTC))
        self.source = source
        self.broker = broker
        self.notifier = notifier or N.LogFileNotifier(config.notification_log, self.clock)
        config.paths.state_dir.mkdir(parents=True, exist_ok=True)
        self.store = store or RuntimeStore(config.runtime_db)
        self.mapping = (P.load_mapping(config.paths.mapping_file, broker)
                        if config.mode == P.PAPER_MODE
                        else MappingPolicy.from_toml(config.paths.mapping_file,
                                                     allow_what_if=allow_what_if_mapping))
        self.mapping.check_policy(config.policy)  # an anchored entry always has a stop
        self.mapping.check_mode(config.mode)  # the entry rule: simulated (paper) modes only
        # Private evidence rides on the decision only for the review log; never serialised.
        self.mapping.collect_vocab_evidence = self.review_log is not None
        self.alerter = Alerter(
            self.store, self.notifier, realert_seconds=config.notify.realert_seconds,
            clock=self.clock,
        )
        if self.review_log is not None:
            self._warn_synced_private_paths()
        # Paper mode: the same core, with the close fix before a non-opening action executes
        core = _PaperCoordinator if config.mode == P.PAPER_MODE else ExecutionCoordinator
        self.coordinator = core(
            broker, config.execution_db, config.policy, execution_config(config, broker),
            clock=self.clock
        )
        self._wire_risk(broker)
        lexicon_sha256 = None
        # Review F3: never created here; a missing or broken queue disables operator actions only.
        self.queue: OperatorQueue | None = None
        self.queue_problem: str | None = None
        try:
            self.replay = _StampingReplay(config.replay_db, self.coordinator, self.clock)
            lexicon = None
            if config.interpreter.lexicon_path is not None:
                raw = None
                if config.mode == P.PAPER_MODE:  # the bytes hashed are the bytes parsed
                    with open(config.interpreter.lexicon_path, "rb") as f:
                        raw = f.read()
                    lexicon_sha256 = hashlib.sha256(raw).hexdigest()
                lexicon, self.mapping.anchor_lexicon = load_lexicons(
                    config.interpreter.lexicon_path, allow_candidate=allow_candidate_lexicon,
                    raw=raw)
            self.interpreter = TklInterpreter(
                context=self.store.load_context(), lexicon=lexicon,
                confirmed_positions=(self._confirmed_positions
                                     if config.interpreter.follow_confirmed_positions else None),
                hold_possibly_not_own_entries=config.interpreter.hold_possibly_not_own_entries)
        except BaseException:
            self.coordinator.close()
            raise
        saved = self.store.get("health", {}) or {}
        self.health = {c: Health(**saved.get(c, {})) for c in COMPONENTS}
        self.cycles = int(self.store.get("cycles", 0) or 0)
        self.last_reconciliation: ReconciliationReport | None = None
        now = self.clock()
        # This process opened its broker session no earlier than now (review N2).
        self.started_at = now
        # Review F7: a live post published before the service first ever started is never acted on.
        first = self.store.get("first_start_at")
        if first is None:
            self.store.put("first_start_at", now.isoformat(), now)
        self.first_start_at = datetime.fromisoformat(first) if first else now
        self.store.event(
            now,
            "SERVICE_START",
            pid=os.getpid(),
            source=source.name,
            cursor=source.cursor(),
            restart=self.cycles > 0,
            what_if_mapping=self.mapping.what_if is not None,
            **({"mode": "shadow", "fills": FILL_LABEL} if self.shadow else {}),
            **({"instructions": P.INSTRUCTIONS_OPERATOR, "evidence": P.OPERATOR_EVIDENCE}
               if self.operator else {}),
        )
        if self.shadow:
            # Review S3: every shadow record is journaled the moment it happens; fills a crash
            # left unjournaled are rebuilt from the simulator and the write-ahead evidence.
            self.broker.journal = lambda event, detail: self.store.event(
                self.clock(), event, **detail)
            self.broker.opening_limit = self._opening_limit
            journaled = {str(e["detail"].get("exec_id")) for e in self.store.events()
                         if e["event"] == "SHADOW_SIMULATED_FILL"}
            for record in self.broker.recover_fill_records(journaled):
                self.store.event(now, "SHADOW_SIMULATED_FILL", **record)
        if self.paper:
            self._paper_block_openings()  # an open exception of the rule survives a restart
            # the binding's limits, once at start: the opening's send deadline (every paper
            # binding, as before); paper-portfolio-1's binding also the close's quote-age limit
            P.hand_limits(self)
            # what the session's approval names (the review's section 1), recorded at start
            self.paper_inputs = P.session_inputs(config, lexicon_sha256=lexicon_sha256,
                                                 replay_sha256=replay_sha256,
                                                 experiment=self.mapping.paper_experiment)
            self.store.event(now, "PAPER_SESSION_INPUTS", **self.paper_inputs)
            self.store.put("paper_inputs", self.paper_inputs, now)

    # ================================================================== cycle

    @property
    def shadow(self) -> bool:
        return self.config.mode == "shadow"

    @property
    def paper(self) -> bool:
        return self.config.mode == P.PAPER_MODE

    @property
    def operator(self) -> bool:
        """A paper session of operator-authored lines (``[paper] instructions = "operator"``)."""
        return self.paper and P.instructions(self.config) == P.INSTRUCTIONS_OPERATOR

    def _operator_line(self, post: SourcePost) -> bool:
        """An OPERATOR_AUTHORED line in an operator session (the only one its lock admits): decided
        as a live line is, at the clock's now, and never before the first start."""
        return self.operator and post.provenance == Provenance.OPERATOR_AUTHORED

    @property
    def _delivery_session(self) -> bool:
        """Paper mode on the collector's delivery file (``format = "sp500_delivery"``): every post
        of the publisher arrives, so step 5's refused exits are classified (A9)."""
        return self.paper and getattr(self.config.source, "format", None) == DELIVERY_FORMAT

    def close(self) -> None:
        """Release the execution store lock (one live coordinator per store). Shadow mode: close
        every held quote stream and disconnect the read-only session first."""
        try:
            if self.shadow:
                failures = self.broker.close()
                self.store.event(self.clock(), "SHADOW_SESSION_CLOSED", cleanup_failures=failures)
            elif self.paper:  # the order session is disconnected; nothing is cancelled
                self.broker.close()
                self.store.event(self.clock(), "PAPER_SESSION_CLOSED")
        finally:
            if self.review_log is not None:
                self.review_log.close()  # its held folder descriptor
            self.coordinator.close()

    @property
    def halted(self) -> bool:
        return self.coordinator.halted()

    def _wire_risk(self, broker: Broker) -> None:
        """The risk gates' family terms and margin figures from the mapping (docs/RISK_GATES.md).
        Under an owner's [risk] table the simulated account starts at the table's allocated
        equity and carries the owner's per-unit margin figures; with none (the cash baseline) the
        simulation keeps no account values, exactly as before."""
        families = {f: e for f, e in self.mapping.entries.items()
                    if isinstance(e, FamilyMapping) and e.execution is not None}
        self.coordinator.risk_families = {f: e.risk_terms() for f, e in families.items()}
        self.coordinator.risk_margin_by_symbol = {
            e.execution.symbol: e.margin.initial for e in families.values() if e.margin}
        risk = self.config.policy.risk
        sim = broker._sim if isinstance(broker, ShadowBroker) else broker
        if risk is None or not isinstance(sim, SimBroker):
            return
        if sim.account_cash is None:
            sim.account_cash = risk.allocated_equity
        sim.margin_per_unit = {e.execution.symbol: (e.margin.initial, e.margin.maintenance)
                               for e in families.values() if e.margin}

    def run_once(self) -> CycleReport:
        now = self.clock()
        report = CycleReport(started_at=now)
        self.cycles += 1
        if self.shadow or self.paper:  # no quote read this cycle is stamped later than any
            self.broker.set_reference_time(now)  # decision's now
        report.halted = self._check_halt(now)
        if self.paper and self._paper_halted(now, report):
            # Paper mode's HALT: no further cycle acts (no broker call at all, no post read);
            # the alert names the order and stays open until the owner clears the marker.
            self._raise_alerts(self.clock(), report)
            self._heartbeat(report)
            return report
        if session_state(self.store)["state"] == LOCKED_OUT:
            # Another account identity: no broker call at all (not even a cancel) until an
            # operator clears the lockout against the expected account. PAPER MODE, ONE EXCEPTION
            # (the lead's decision with the review of 9b41e1f): the binding's ``watch`` (above, in
            # ``_paper_halted``, and between cycles, ``_paper_wait``) still SECURES under a
            # lockout: it reads, cancels a sold exit's sibling, cancels an entry past its send
            # deadline and, halted, retries the one cancel its HALT named (the narrow retry). A
            # cancel adds no exposure, and the order session's own identity gate (a
            # READY session) still binds it. Nothing is placed or amended by any path. No
            # operator tool runs in paper mode, so there a lockout cannot be cleared: it ends the
            # session (docs/RUNTIME.md).
            report.skipped = "identity_lockout"
            self._apply_operator_requests(locked_out=True)
            self._raise_alerts(self.clock(), report)
            self._heartbeat(report)
            return report
        broker_ok = False
        if not self.health["broker"].due(now):
            report.skipped = "broker_backoff"
        else:
            broker_ok = self._probe_broker(now)
            if not broker_ok:
                locked = session_state(self.store)["state"] == LOCKED_OUT
                report.skipped = "identity_lockout" if locked else "broker_unavailable"
        if broker_ok:
            broker_ok = self._recover(now)
            if not broker_ok:
                report.skipped = "broker_unavailable"
        if broker_ok and self.paper and self._paper_halted(self.clock(), report):
            broker_ok = False  # halted during this cycle's reads: nothing further acts
        if broker_ok and session_state(self.store)["state"] != CONNECTED:
            self._complete_resync(now)
        if broker_ok:
            self._apply_operator_requests()
            self._refresh_runtime_exceptions(now)
            if not (self.health["source"].due(now) and self.health["pipeline"].due(now)):
                report.skipped = "source_backoff"
            else:
                self._poll_and_process(now, report)
            # Read-only; skipped while the broker is unreachable (the last report stays in view).
            self._reconcile(report)
            settlement.lift_verified_blocks(self.coordinator)
            self._check_roll_windows(now)
            self._run_exit_report_check(self.clock())
        report.halted = self._check_halt(self.clock()) or report.halted
        self._settle_working_rows(self.clock())
        self._journal_shadow_fills()
        if self.paper:  # what the binding secured or cancelled during this cycle
            self._journal_paper_reports(self.clock())
        self._raise_alerts(self.clock(), report)
        self._heartbeat(report)
        return report

    def run_forever(
        self,
        *,
        stop: Callable[[], bool] = lambda: False,
        sleep: Callable[[float], None] | None = None,
        max_cycles: int | None = None,
    ) -> None:
        import time

        sleep = sleep or time.sleep
        n = 0
        while not stop():
            self.run_once()
            n += 1
            if max_cycles is not None and n >= max_cycles:
                return
            if self.paper:
                self._paper_wait(self.next_delay(), sleep)
            else:
                sleep(self.next_delay())

    def _paper_wait(self, delay: float, sleep: Callable[[float], None]) -> None:
        """Paper mode, between cycles: the binding looks at the index exits every
        ``P.WATCH_SECONDS`` (in memory; it reads and acts only when an exit has sold: its sibling
        secured, else the HALT, which ends the wait so the next cycle reports it). Already halted
        when the wait begins (the cycle reported it), the wait runs its whole length (no busy
        loop) while the binding's look runs the narrow retry at its own interval; every attempt
        is journaled at once, and one that ends the retry ends the wait (alerted at once)."""
        steps = max(1, int(delay / P.WATCH_SECONDS))
        halted = self.broker.halted() is not None
        for _ in range(steps):
            sleep(min(P.WATCH_SECONDS, delay))
            try:
                self.broker.watch()
            except BrokerError:
                if not halted:
                    return
                ended = any(r.get("outcome") for r in self.broker.retry_reports)
                if self.broker.retry_reports:
                    self._journal_paper_reports(self.clock())
                if ended:
                    return

    def next_delay(self) -> float:
        """Seconds until the next cycle: the source cadence (slowed by rate limits), or sooner when
        a backoff ends sooner; never below 50 ms."""
        cadence = self.config.service.cadence_seconds
        delay = self.source.next_poll_delay(cadence)
        now = self.clock()
        for h in self.health.values():
            if h.next_attempt_at is not None:
                wait = (datetime.fromisoformat(h.next_attempt_at) - now).total_seconds()
                delay = max(delay, wait) if wait > 0 else delay
        return max(0.05, delay)

    # ================================================================== stages

    def _check_halt(self, now: datetime) -> bool:
        halted = self.halted
        if halted:
            was_open = any(a["key"] == "HALT" for a in self.store.alerts(open_only=True))
            self.alerter.raise_(
                "HALT",
                N.HALT_ENGAGED,
                "Emergency halt engaged",
                "Halt file present: no new order or amendment; working entries are "
                "cancelled and protective orders still follow the position.",
                now,
            )
            if not was_open:
                self.store.event(now, "HALT_ENGAGED", halt_file=str(self.config.paths.halt_file))
        elif self.alerter.sweep("HALT", set(), now, cleared_kind=N.HALT_CLEARED,
                                cleared_title="Emergency halt cleared"):
            self.store.event(now, "HALT_CLEARED")
        return halted

    # ------------------------------------------------------------------ paper mode (paper-runtime-1)

    def _paper_halted(self, now: datetime, report: CycleReport) -> bool:
        """Paper mode: the binding looks at the index exits first (``watch``: an exit that sold
        has its sibling secured, or the binding HALTS). True while halted: the cycle then does
        nothing further with the broker (not even a read) and reads no post."""
        try:
            self.broker.watch()
        except BrokerError:
            pass  # the HALT (or a failed read inside it): decided below from the marker
        self._journal_paper_reports(now)
        text = self.broker.halted()
        if text is None:
            return False
        report.skipped, report.halted = "paper_halt", True
        if self.store.get("paper_halt") != text:
            self.store.put("paper_halt", text, now)
            self.store.event(now, "PAPER_HALT", detail=text[:1000])
        return True

    def _journal_paper_reports(self, now: datetime) -> None:
        try:  # paper-portfolio-1's first-session evidence (its delegate returns at once for every
            P.journal_evidence(self, now)  # other binding); whatever it does, nothing reaches
        except Exception as exc:  # noqa: BLE001 - the cycle: the HALT check runs as before; noted
            try:  # as the hook's are (counted, journaled at the next call; nothing for any other)
                P.evidence_problem(self, exc)
            except Exception:  # noqa: BLE001, S110
                pass
        for rec in self.broker.take_sibling_reports():
            self.store.event(now, "PAPER_SIBLING_SECURED" if rec.get("result") == "SECURED"
                             else "PAPER_SIBLING_NOT_SECURED", **rec)
        for rec in self.broker.take_entry_reports():
            self.store.event(now, "PAPER_ENTRY_CANCELLED_AT_DEADLINE"
                             if rec.get("confirmed_by_read") else "PAPER_ENTRY_DEADLINE", **rec)
        for rec in self.broker.take_retry_reports():  # the narrow retry while halted
            self.store.event(now, "PAPER_HALT_RETRY_ENDED" if rec.get("outcome")
                             else "PAPER_HALT_RETRY", **rec)
        problems, self.broker.record_problems = self.broker.record_problems, []
        known = self.store.get(PAPER_RECORD_KEY)
        last = (known or {}).get("detail")
        for text in problems:
            if text != last:  # the same failure again: journaled once
                self.store.event(now, "PAPER_SENT_RECORD_NOT_WRITTEN", detail=text)
                last = text
        # The record's state for the alert, kept across a restart (the review of 9b41e1f: the
        # event alone did not alert). Resolved once this process wrote the record again, or
        # (``_paper_reconcile``) once no order of the experiment works at the broker.
        # An earlier process's gap is kept as it is: no later write can fill it.
        unwritten, mine = self.broker.record_unwritten, self.started_at.isoformat()
        if unwritten is not None and (not known or (known.get("process") == mine
                                                    and known.get("detail") != unwritten)):
            self.store.put(PAPER_RECORD_KEY, {"detail": unwritten, "since": now.isoformat(),
                                              "process": mine}, now)
        elif unwritten is None and known and known.get("process") == mine:
            self.store.put(PAPER_RECORD_KEY, None, now)
            self.store.event(now, "PAPER_SENT_RECORD_WRITTEN")

    def _paper_block_openings(self) -> None:
        """No opening while an exception of the reconciliation rule is open (the binding refuses
        a BUY frame, ``IndexExitPaperBroker.opening_block``)."""
        open_ = [e for e in self.coordinator.store.exceptions(open_only=True)
                 if e.kind == P.WORKING_WHILE_FLAT]
        self.broker.opening_block = ("; ".join(f"{e.order_ref}" for e in open_) + " works while "
                                     "no share is held") if open_ else None

    def _paper_reconcile(self, now: datetime, report: CycleReport) -> None:
        """THE RECONCILIATION RULE of paper mode (``runtime.paper.working_while_flat``): every
        working order of the experiment while the ledger or the broker holds no share opens an
        exception (blocking every opening) that names it; it resolves once the order is gone."""
        ex = self.coordinator.store
        try:
            found = P.working_while_flat(self.coordinator, self.broker)
        except BrokerError:
            return  # unreadable: nothing concluded (the core's report says so)
        refs = {ref for ref, _ in found}
        for ref, text in found:
            if ex.raise_exception(now, WORKING_WHILE_FLAT, text, order_ref=ref):
                ex.log(now, P.WORKING_WHILE_FLAT, order_ref=ref, detail=text)
        for e in ex.exceptions(open_only=True):
            if e.kind == P.WORKING_WHILE_FLAT and e.order_ref not in refs:
                ex.resolve_exceptions(now, P.WORKING_WHILE_FLAT, order_ref=e.order_ref)
                ex.log(now, f"{P.WORKING_WHILE_FLAT}_RESOLVED", order_ref=e.order_ref)
        self._paper_block_openings()
        if found:
            report.reconciliation_clean = False
            report.unexplained.append(P.WORKING_WHILE_FLAT)
        # an unwritten record left by an earlier process matters no more once nothing works
        if self.store.get(PAPER_RECORD_KEY) and self.broker.record_unwritten is None:
            try:
                left = self.broker.experiment_orders()
            except BrokerError:
                return
            if not left:
                self.store.put(PAPER_RECORD_KEY, None, now)
                self.store.event(now, "PAPER_SENT_RECORD_NO_LONGER_NEEDED",
                                 rule="no order of the experiment works at the broker")

    def _probe_broker(self, now: datetime) -> bool:
        try:
            if not broker_connected(self.broker):
                reconnect = getattr(self.broker, "reconnect", None)
                if not callable(reconnect):
                    raise BrokerError("broker session is down")
                self.store.event(now, "BROKER_RECONNECT_ATTEMPT",
                                 after_failures=self.health["broker"].consecutive_failures)
                reconnect()  # the adapter's own identity checks run again here
            identity = session_identity(self.broker)
        except BrokerIdentityError as exc:  # (the owner's C12: its own reason, portfolio only)
            self._lockout(now, P.lockout_reason(self, exc), _safe_error(exc))
            return False
        except Exception as exc:  # noqa: BLE001 - any broker fault is a broker failure
            self._failure("broker", exc, now)
            self._session_lost(now, exc)
            return False
        problem = self._identity_problem(identity, now)
        if problem:
            self._lockout(now, problem, f"session account {identity.get('account')}")
            return False
        try:
            # Every read the coordinator depends on (review F1), not only open orders.
            self.broker.open_orders()
            self.broker.executions()
            self.broker.completed_orders(since=now)
            self.broker.positions()
            if self.source.realtime:
                self._publish_mock_quotes(now)
            if self.shadow:  # simulated stops and targets see the real market every cycle
                self.broker.refresh_quotes()
        except Exception as exc:  # noqa: BLE001 - any broker fault is a broker failure
            self._failure("broker", exc, now)
            self._session_lost(now, exc)
            return False
        self._success("broker", now)
        return True

    def _recover(self, now: datetime) -> bool:
        """Every cycle, not only when a post arrives: intents of unknown outcome are looked up
        again (they settle over time) and broker fills such as a triggered stop are applied."""
        try:
            self.coordinator.recover()
        except Exception as exc:  # noqa: BLE001
            self._failure("broker", exc, now)
            self._session_lost(now, exc)
            return False
        return True

    # ================================================================== broker session

    def _identity_problem(self, identity: dict[str, str], now: datetime) -> str | None:
        """The session must be the configured account, and the same session identity as the last
        one this service accepted (an operator lockout clear re-accepts it)."""
        if identity.get("account") != self.config.execution.expected_account:
            return "ACCOUNT_MISMATCH"
        known = self.store.get("broker_identity")
        if known is None:
            self.store.put("broker_identity", identity, now)
            return None
        return None if known == identity else "SESSION_IDENTITY_CHANGED"

    def _session_lost(self, now: datetime, exc: BaseException) -> None:
        """The broker is unreadable: block new exposure until reconnect and resync complete."""
        session = session_state(self.store)
        if session["state"] == LOCKED_OUT:
            return
        if session["state"] in (CONNECTED, RESYNCING):
            # Review F4: a loss during the resync is a new outage: reported, back to
            # DISCONNECTED, and everything adopted since the last report is reported again on
            # the next reconnect.
            during = session["state"] == RESYNCING
            mark = (
                int(session.get("reported_through", session.get("journal_mark", 0)))
                if during else max((e.seq for e in self.coordinator.store.journal()), default=0)
            )
            self.store.put(SESSION_KEY, {"state": DISCONNECTED, "since": now.isoformat(),
                                         "journal_mark": mark, "reason": _safe_error(exc)}, now)
            self.store.event(now, "BROKER_SESSION_LOST", error=_safe_error(exc),
                             during_resync=during)
        self.coordinator.store.raise_exception(
            now, BROKER_RECONNECT_PENDING,
            "broker session lost; every OPEN and ADD is refused until it is back, a full sync "
            "succeeded and a reconciliation shows nothing unexplained",
        )
        self.coordinator.mark_broker_unreadable("probe", BrokerError(_safe_error(exc)))

    def _complete_resync(self, now: datetime) -> None:
        """After a reconnect (recover() has just completed a full sync): reconcile, report what
        changed at the broker meanwhile, and lift the block only when nothing is unexplained."""
        session = session_state(self.store)
        rec = self.coordinator.reconcile(now)
        if any(d.kind == DiscrepancyKind.BROKER_UNREADABLE for d in rec.discrepancies):
            return
        if not session.get("reported"):
            changes = self._changes_since(int(session.get("journal_mark", 0)))
            down = (now - datetime.fromisoformat(session["since"])).total_seconds() \
                if session.get("since") else None
            self.store.event(now, "BROKER_RECONNECTED", down_seconds=down, **changes)
            self.alerter.event(
                f"EVENT:RECONNECTED:{now.isoformat()}",
                N.BROKER_RECONNECTED,
                "Broker session restored",
                f"down {down:.0f} s; adopted from broker evidence: "
                f"{len(changes['fills'])} fill(s) {changes['fills']}, ended {changes['ended']}"
                if down is not None else f"adopted: {changes}",
                now,
            )
            session = {**session, "state": RESYNCING, "reported": True, "reported_through": max(
                (e.seq for e in self.coordinator.store.journal()), default=0)}
            self.store.put(SESSION_KEY, session, now)
        unexplained = [d.kind.value for d in rec.unexplained]
        if unexplained:
            if session.get("waiting_on") != unexplained:
                self.store.event(now, "BROKER_RESYNC_WAITING", unexplained=unexplained)
                self.store.put(SESSION_KEY, {**session, "waiting_on": unexplained}, now)
            return
        self.coordinator.store.resolve_exceptions(now, BROKER_RECONNECT_PENDING, idea_id=None)
        self.store.put(SESSION_KEY, {"state": CONNECTED, "since": now.isoformat()}, now)
        self.store.event(now, "BROKER_RESYNCED", rule="full sync and reconciliation succeeded")

    def _changes_since(self, mark: int) -> dict:
        fills, ended = [], {}
        for e in self.coordinator.store.journal():
            if e.seq <= mark or e.event not in ADOPTED_EVENTS:
                continue
            if e.event == "FILL":
                fills.append(f"{e.order_ref}:{e.detail.get('quantity')}")
            elif e.event.startswith("INTENT_"):
                ended[e.order_ref] = e.event.removeprefix("INTENT_")
            elif e.order_ref:
                ended.setdefault(e.order_ref, e.event)
        return {"fills": fills, "ended": ended}

    def _lockout(self, now: datetime, reason: str, detail: str) -> None:
        """Another account identity (or a failed identity check): stop touching the broker, engage
        the halt, block exposure, alert. Only an operator request clears it."""
        session = session_state(self.store)
        mark = session.get("journal_mark") or max(
            (e.seq for e in self.coordinator.store.journal()), default=0
        )
        self.store.put(SESSION_KEY, {"state": LOCKED_OUT, "since": now.isoformat(),
                                     "reason": reason, "journal_mark": mark}, now)
        halt = self.config.paths.halt_file
        if not halt.exists():
            halt.parent.mkdir(parents=True, exist_ok=True)
            halt.write_text(f"engaged by the service at {now.isoformat()}: {reason}\n")
        self.coordinator.store.raise_exception(
            now, BROKER_RECONNECT_PENDING, P.lockout_record_text(self, reason, detail, now)
        )
        self.store.event(now, "BROKER_IDENTITY_LOCKOUT", reason=reason, detail=detail)
        self._check_halt(now)

    def _open_queue(self) -> OperatorQueue | None:
        """The operator queue, or None with ``queue_problem`` set: QUEUE_NOT_INITIALISED (never
        created), QUEUE_LOST (missing, or lacking a request the execution journal shows applied,
        although the journal references requests from it)
        or QUEUE_UNREADABLE (unreadable or corrupt). Never recreated here (review F3)."""
        try:
            if self.queue is not None:
                self.queue.check()
            else:
                self.queue = OperatorQueue(self.config.operator_db)
            # Review N3: a valid queue that lacks a request the execution journal shows applied
            # (swapped for another file, an empty one above all) is treated as lost.
            missing = self._journal_request_ids() - self.queue.known_uids()
            if not missing:
                return self.queue
            self.queue = None
            problem = "QUEUE_LOST"
            if self.queue_problem != problem:
                self.store.event(self.clock(), "OPERATOR_QUEUE_LACKS_APPLIED_REQUESTS",
                                 missing=len(missing), path=str(self.config.operator_db))
        except OperatorQueueUnavailable as exc:
            self.queue = None
            problem = exc.reason
        except (sqlite3.DatabaseError, OSError):
            self.queue = None
            problem = "UNREADABLE"
        if problem == "NOT_INITIALISED":
            problem = "QUEUE_LOST" if self._journal_request_ids() else "QUEUE_NOT_INITIALISED"
        elif problem != "QUEUE_LOST":
            problem = "QUEUE_UNREADABLE"
        self._queue_unavailable(problem)
        return None

    def _journal_request_ids(self) -> set[str]:
        """The ids of every operator request the execution journal records a result for."""
        return {
            str(e.detail["request_id"]) for e in self.coordinator.store.journal()
            if e.event.startswith("OPERATOR_") and e.detail.get("request_id")
        }

    def _queue_unavailable(self, problem: str) -> None:
        now = self.clock()
        if problem != self.queue_problem:
            self.store.event(now, "OPERATOR_QUEUE_UNAVAILABLE", problem=problem,
                             path=str(self.config.operator_db))
        self.queue_problem = problem
        self.queue = None
        self.alerter.raise_(
            "OPERATOR:QUEUE", N.OPERATOR_QUEUE_UNAVAILABLE, "Operator actions disabled",
            f"{problem}: the operator queue {self.config.operator_db} is unusable, so no operator "
            "request is applied; the trading loop, exits, protection upkeep and the heartbeat "
            "keep running. " + (
                "Run `scripts/tb_operator.py init` once." if problem == "QUEUE_NOT_INITIALISED"
                else "Restore the queue file, or move the file aside and initialise a new one "
                "with `scripts/tb_operator.py init --replace-lost` after checking the request "
                "history."
            ), now,
        )

    def _apply_operator_requests(self, *, locked_out: bool = False) -> None:
        queue = self._open_queue()
        if queue is None:
            return
        # paper mode (DECIDED 94): only paper-portfolio-1's queue of attributions is applied, then
        # recorded in its campaign journal (runtime.paper; every other mode: nothing here)
        if self.paper and P.operator_queue_refused(self, queue):
            return
        try:
            results = apply_pending(
                coordinator=self.coordinator, runtime_store=self.store, queue=queue,
                expected_account=self.config.execution.expected_account, clock=self.clock,
                locked_out=locked_out,
                require_full_reconnect=self.config.service.lockout_clear_requires_full_reconnect,
                session_opened_at=self.started_at,
            )
        except (OperatorQueueUnavailable, sqlite3.DatabaseError, OSError):
            self._queue_unavailable("QUEUE_UNREADABLE")
            return
        if self.paper:
            P.operator_requests_applied(self, results)
        if self.queue_problem is not None:
            self.store.event(self.clock(), "OPERATOR_QUEUE_RESTORED", was=self.queue_problem)
            self.queue_problem = None
        self.alerter.sweep("OPERATOR:QUEUE", set(), self.clock())
        for r in results:
            self.alerter.event(
                f"EVENT:OPERATOR:{r['uid']}",
                N.OPERATOR_ACTION,
                f"Operator {r['action']} {r['status']}",
                f"request {r['request_id']} {r['action']} {r['target']} {r['outcome'] or ''}: "
                f"{r['status']} {', '.join(r['reasons'])}".strip(),
            )

    def _publish_mock_quotes(self, at: datetime) -> None:
        """Mock mode only: a static simulated market, republished so quotes stay fresh."""
        set_quote = getattr(self.broker, "set_quote", None)
        if set_quote is None:
            return
        for symbol, q in self.config.mock.quotes.items():
            set_quote(symbol, q.bid, q.ask, received_at=at)

    def _poll_and_process(self, now: datetime, report: CycleReport) -> None:
        report.polled = True
        before = self.source.cursor()
        try:
            self._poll_and_process_inner(now, report)
        finally:
            after = self.source.cursor()
            if after != before or self.store.get("cursor_changed_at") is None:
                self.store.put("cursor_changed_at", self.clock().isoformat(), self.clock())

    def _poll_and_process_inner(self, now: datetime, report: CycleReport) -> None:
        try:
            posts = self.source.poll()
        except SourceError as exc:
            self._failure("source", exc, now, retry_after=exc.retry_after)
            report.faults.append(_safe_error(exc))
            return
        except Exception as exc:  # noqa: BLE001
            self._failure("source", exc, now)
            report.faults.append(_safe_error(exc))
            return
        self._success("source", now)
        if self.operator:  # what the chain reader found beyond one line's refusal
            self._operator_notices()
        for post in posts:
            try:
                held, duplicate = self._handle(post)
            except Exception as exc:  # noqa: BLE001 - recorded; the cursor stays before this post
                component = "broker" if isinstance(exc, BrokerError) else "pipeline"
                self.store.event(
                    self.clock(),
                    "POST_PROCESSING_FAILED",
                    source_id=post.source_id,
                    revision=post.revision,
                    post_id=post.post_id,
                    error=_safe_error(exc),
                )
                self._failure(component, exc, self.clock())
                report.faults.append(_safe_error(exc))
                return
            self.source.commit(post)
            report.posts_processed += 1
            report.held_actions += held
            report.duplicates += int(duplicate)
        self._success("pipeline", now)

    def _handle(self, post: SourcePost) -> tuple[int, bool]:
        """One post through the whole pipeline. Returns (held action count, duplicate)."""
        if self.paper:  # THE PROVENANCE LOCK: before anything acts on the line
            refused = (P.line_problem(post, P.INSTRUCTIONS_OPERATOR, self.source.verdict(post))
                       if self.operator else P.line_problem(post))
            if refused:
                self._paper_line_refused(post, refused)
                return 0, False
        if (post.is_live or self._operator_line(post)) and post.published_at < self.first_start_at:
            # Existed before the first run: consumed and journaled by identity, never acted on.
            self.store.event(
                self.clock(),
                "POST_BEFORE_FIRST_START",
                source_id=post.source_id,
                post_id=post.post_id,
                revision=post.revision,
                published_at=post.published_at.isoformat(),
                first_start_at=self.first_start_at.isoformat(),
            )
            return 0, False
        if self.source.realtime or post.is_live or self._operator_line(post):
            decision_now = self.clock()
        else:
            # Historical replay: decide as of the moment the post became available, exactly as
            # tkl_interpreter.replay_posts does; the mock market is stamped at that moment too.
            lag = getattr(self.config.source, "lag_seconds", 0.0)
            decision_now = post.available_at + timedelta(seconds=lag)
            self._publish_mock_quotes(decision_now)
        if self.shadow or self.paper:
            self.broker.set_reference_time(decision_now)
        if self.paper:  # the opening's send deadline counts the signal's age from this
            self.broker.set_decision(post.published_at)
        if self.shadow:
            self.broker.take_quote_log()  # reads before this post are not its decision
        interpreted = self.interpreter.interpret(post)
        interpreted_at = self.clock()
        recorded = self._recorded_mappings()
        mapped, decisions = self.mapping.apply(
            group_linked_actions(interpreted),
            clauses={c.action_id: c.clause for c in interpreted.classifications},
            now=decision_now,
            held=self._held_contracts(),
            recorded=recorded,
            post_text=post.text,  # an option must be one leg across the whole post
            # The interpreter's price mentions per action, as (role, value): read only by an
            # entry with entry_rule = REFERENCE_AS_COLLAR, for its entry anchor.
            levels={c.action_id: [(m.role.value, m.value) for m in c.prices]
                    for c in interpreted.classifications},
        )
        quotes = self._gate_quotes(mapped, decisions, decision_now, recorded)
        if self.paper:  # paper-portfolio-1: openings sized from the broker's balance (else as is)
            mapped, quotes = P.size_openings(self, post, mapped, decisions, quotes, decision_now)
        self.replay.gate_stamps = {}
        source = post.to_replay_source()
        result = self.replay.process(source, mapped, quotes, now=decision_now)
        self._record_idea_mappings(source.source_id, mapped, decisions)
        decided_at = self.clock()
        self.interpreter.observe(post, interpreted)

        by_id = {a.action_id: a for a in mapped.actions}
        decision_by_id = {d.action_id: d for d in decisions}
        rows, exceptions = [], []
        source_block = result.duplicate and any(o.action_id == "_source" for o in result.outcomes)
        for o in result.outcomes:
            a = by_id.get(o.action_id)
            d = decision_by_id.get(o.action_id)
            stamp = (
                None if result.duplicate else self.replay.gate_stamps.get(o.action_id, decided_at)
            )
            rows.append(
                {
                    "action_id": o.action_id,
                    "action": a.action.value if a else None,
                    "timing": a.timing.value if a else None,
                    "asset": a.source_market_symbol if a else None,
                    "side": a.position_side.value if a and a.position_side else None,
                    "mapping_status": d.status if d else None,
                    "mapping_basis": d.basis if d else None,
                    "mapping_reason": d.reason if d else None,
                    "mapping_family": d.family if d else None,
                    "broker_symbol": d.broker_symbol if d else None,
                    "status": o.status,
                    "reasons": _json(o.reasons),
                    "order_ref": o.order_ref,
                    "gate_decided_at": stamp.isoformat() if stamp else None,
                }
            )
            if (
                o.status == "HALTED"
                and a is not None
                and a.action in (Action.REDUCE, Action.CLOSE, Action.MODIFY)
                and not result.duplicate
            ):
                # Review F12: the stop at the broker stays; a human must know the exit was refused.
                self.notifier.notify(
                    N.HALTED_ACTION_REFUSED,
                    "Exit or amendment refused: halt engaged",
                    f"idea {a.idea_reference or '-'} action {a.action.value} ({o.action_id}) "
                    f"ref {o.order_ref or '-'}: {', '.join(o.reasons)}",
                )
            if o.status in HELD_STATUSES and (not result.duplicate or source_block):
                exceptions.append(
                    {
                        "kind": f"SIGNAL_{o.status}",
                        "source_id": post.source_id,
                        "revision": post.revision,
                        "action_id": o.action_id,
                        "order_ref": o.order_ref,
                        "reasons": list(o.reasons),
                        "detail": (a.action.value if a else "post") + " not traded",
                    }
                )
        signal = {
            "source_name": self.source.name,
            "source_id": post.source_id,
            "post_id": post.post_id,
            "revision": post.revision,
            "post_hash": post.text_sha256,
            "provenance": post.provenance.value,
            "verified_author": int(post.verified_author),
            "text_complete": int(post.text_complete),
            "text_len": len(post.text),
            "media_count": len(post.media),
            "links": _json(sorted({link.relation for link in post.links})),
            "published_at": post.published_at.isoformat(),
            "revised_at": post.revised_at.isoformat() if post.revised_at else None,
            "received_at": post.received_at.isoformat(),
            "interpreted_at": interpreted_at.isoformat(),
            "decided_at": decided_at.isoformat(),
            "decision_now": decision_now.isoformat(),
            "duplicate": int(result.duplicate),
            "hydrated": int(result.hydrated),
        }
        report_kv, report_events = (
            self._exit_report_records(post, interpreted, decided_at)
            if self.config.interpreter.follow_confirmed_positions else (None, None))
        self.store.record_signal(
            signal=signal,
            actions=rows,
            exceptions=exceptions,
            context=self.interpreter.context,
            at=decided_at,
            kv=report_kv,
            events=report_events,
        )
        if self.shadow:
            # What each decision was made on: the label, reason and per-side ages of every quote
            # read for this post, in order (public codes and numbers only).
            self.store.event(
                decided_at, "SHADOW_DECISION_QUOTES", source_id=post.source_id,
                revision=post.revision, post_id=post.post_id,
                decisions=[{"action_id": r["action_id"], "status": r["status"],
                            "order_ref": r["order_ref"]} for r in rows],
                quotes=self.broker.take_quote_log())
            self._journal_shadow_fills()
        if self.review_log is not None and not result.duplicate:
            self._write_review_log(post, result.outcomes, decision_by_id, decided_at)
        return len(exceptions), result.duplicate

    def _paper_line_refused(self, post: SourcePost, why: str) -> None:
        """THE PROVENANCE LOCK (paper mode; the owner's decision of 2 December 2026, DECIDED 82):
        a replay line whose provenance is not ``LIVE_API_USER_CONTEXT`` is consumed and refused
        before anything acts on it. It is never interpreted, never observed into the publisher's
        book (the lines that follow are read against the book as the live lines made it), never
        mapped, gated, decided or executed, and no quote is read for it. Journaled
        (``PAPER_REPLAY_LINE_NOT_LIVE``) and alerted once, by identifiers and its provenance only
        (never its text)."""
        now = self.clock()
        provenance = getattr(post.provenance, "value", str(post.provenance))
        if self.operator:
            self._operator_line_refused(post, why, provenance, now)
            return
        self.store.event(now, P.LINE_NOT_LIVE, reason=why, source_id=post.source_id,
                         post_id=post.post_id, revision=post.revision, provenance=provenance,
                         published_at=post.published_at.isoformat(),
                         received_at=post.received_at.isoformat(),
                         rule="paper mode acts only on a line written live "
                              "(provenance LIVE_API_USER_CONTEXT); nothing of this one was acted on")
        self.alerter.event(
            f"EVENT:PAPER:LINE_NOT_LIVE:{post.source_id}:{post.revision}",
            N.PAPER_REPLAY_LINE_NOT_LIVE, "Replay line refused: not written live",
            f"replay line {post.source_id} (post {post.post_id}, revision {post.revision}) has "
            f"provenance {provenance}, not LIVE_API_USER_CONTEXT: refused before anything acted "
            "on it (not interpreted, decided or sent; not in the publisher's book). Paper mode "
            "acts only on a line written live, published_at the moment it is written "
            "(docs/RUNTIME.md, paper mode)", now)

    def _operator_line_refused(self, post: SourcePost, why: str, provenance: str,
                               now: datetime) -> None:
        """THE LOCK of an operator session (the owner's DECIDED 91): a line that is not an
        OPERATOR_AUTHORED line as the one writer writes it, at an unbroken place in its file's
        chain, is consumed and refused before anything acts on it, exactly as a refused line of a
        live session is (``_paper_line_refused``). Journaled (``PAPER_OPERATOR_LINE_REFUSED``,
        the reason naming the rule) and alerted once, by identifiers and times only."""
        self.store.event(now, P.OPERATOR_LINE_REFUSED, reason=why, source_id=post.source_id,
                         post_id=post.post_id, revision=post.revision, provenance=provenance,
                         published_at=post.published_at.isoformat(),
                         received_at=post.received_at.isoformat(),
                         rule="an operator session acts only on a line the owner wrote through "
                              "the one writer (OPERATOR_AUTHORED, stamped and chained); nothing "
                              "of this one was acted on")
        self.alerter.event(
            f"EVENT:PAPER:OPERATOR_LINE_REFUSED:{post.source_id}:{post.revision}",
            N.PAPER_OPERATOR_LINE_REFUSED, "Operator line refused: nothing acted on",
            f"replay line {post.source_id} (revision {post.revision}, provenance {provenance}, "
            f"stamped {post.published_at.isoformat()}) refused before anything acted on it: "
            f"{why}. Write the instruction again with scripts/paper_operator_line.py if it still "
            "stands (docs/RUNTIME.md, paper mode)", now)

    def _operator_notices(self) -> None:
        """What the operator reader found that is not one line's refusal: a broken chain (that
        line and every later line of the file are refused until a new file) and a new file. Each
        journaled and alerted once, by identifiers only. And a file's lines never read: journaled
        at every opening of the file; while unacknowledged, ONE raised alert keyed by the file,
        notified at each opening (a start, the switch to it), re-sent on the session's re-alert
        schedule, resolved once the reader no longer names them (the acknowledgment)."""
        now = self.clock()
        opened = set()
        for event, detail in self.source.take_notices():
            self.store.event(now, event, **detail)
            if event == OL.CHAIN_BROKEN:
                self.alerter.event(  # the file by its id, or its first line's hash if it has none
                    f"EVENT:PAPER:OPERATOR_CHAIN_BROKEN:{detail.get('file') or detail.get('first')}"
                    f":{detail['line']}",
                    N.PAPER_OPERATOR_CHAIN_BROKEN, "Operator file broken: its lines are refused",
                    f"the operator file {detail.get('file')} is broken at line {detail['line']}: "
                    f"{detail['reason']}. That line and every later line of this file are "
                    "refused, nothing of them acted on. Start a new file "
                    "(scripts/paper_operator_line.py --config <config> --new-file; the old one is "
                    "kept as evidence) and write the instruction again", now)
            elif event == OL.NEW_FILE:
                self.alerter.event(
                    f"EVENT:PAPER:OPERATOR_NEW_FILE:{detail['file'] or detail['first']}",
                    N.PAPER_OPERATOR_NEW_FILE,
                    "Operator file: a new file is read",
                    f"the operator file is now {detail['file']} (read from its first line); the "
                    f"old file {detail.get('old_file')} was read through line "
                    f"{detail.get('old_lines_read')}" + _old_file_unread(detail), now)
            elif event == OL.LINES_NEVER_READ:
                opened.add(OPERATOR_NEVER_READ_PREFIX + detail["file"])
        keep = set()
        never_read = self.source.lines_never_read
        if never_read is not None:
            key = OPERATOR_NEVER_READ_PREFIX + never_read["file"]
            if key in opened:  # an opening: a new occurrence, notified at once
                self.alerter.sweep(key, set(), now)
            keep.add(key)
            self.alerter.raise_(key, N.PAPER_OPERATOR_LINES_NEVER_READ,
                                "Operator lines never read", _never_read_message(never_read), now)
        if keep or self.store.open_alerts_under(OPERATOR_NEVER_READ_PREFIX):
            self.alerter.sweep(OPERATOR_NEVER_READ_PREFIX, keep, now)

    def _journal_shadow_fills(self) -> None:
        """Records buffered before a journal was attached, and the stream-cap alert."""
        if not self.shadow:
            return
        for record in self.broker.take_fill_log():
            record = dict(record)
            self.store.event(self.clock(), record.pop("event", "SHADOW_SIMULATED_FILL"),
                             **record)
        now = self.clock()
        keep = set()
        for key, since in self.broker.cap_refusals.items():
            keep.add(f"SHADOW:CAP:{key}")
            self.alerter.raise_(
                f"SHADOW:CAP:{key}", N.SHADOW_STREAM_CAP_REACHED, "Quote stream cap reached",
                f"{key}: no quote stream (cap reached since {since}; every stream is held by a "
                "contract with a working simulated order or position): its quote is "
                "unavailable and its entries hold", now)
        self.alerter.sweep("SHADOW:CAP:", keep, now)
        keep = set()
        for ref, r in self.broker.open_cancel_refusals().items():
            key = f"SHADOW:CANCEL_REFUSED:{ref}"
            keep.add(key)
            self.alerter.raise_(
                key, N.SHADOW_OPENING_CANCEL_REFUSED, "Shadow opening cancel refused",
                f"{ref} {r['contract_key']}: {r['code']}: the simulator refused the shadow "
                f"cancel of this resting opening order on a read that did not qualify it (since "
                f"{r['since']}); that read was not published, so nothing matched on it. The "
                "cancel is tried again at the next read that does not qualify it; the alert "
                "closes once a read qualifies the order, the cancel succeeds or the order ends",
                now)
        self.alerter.sweep("SHADOW:CANCEL_REFUSED:", keep, now)

    def _opening_limit(self, order_ref: str) -> float | None:
        """The per-side quote age an opening order was approved under: the anchored rule's
        ``anchor_max_quote_age_seconds``, else the policy's ``max_quote_age_seconds``. None (never
        matched) when the intent or its plan cannot be read."""
        intent = self.coordinator.intent(order_ref)
        if intent is None:
            return None
        try:
            plan = ExecutionPlan.model_validate_json(intent.plan) if intent.plan else None
        except ValueError:
            return None
        if plan is not None and plan.entry_rule == "REFERENCE_AS_COLLAR":
            return plan.anchor_max_quote_age_seconds
        return float(self.config.policy.max_quote_age_seconds)

    def _warn_synced_private_paths(self) -> None:
        """Review S5 and the Product Owner's path policy: a private file in a cloud-synced folder
        or in a git work tree other than this program's is allowed but alerted once at start, by
        path class only."""
        now = self.clock()
        for label, path in (("review_log", self.config.interpreter.review_log_path),
                            ("lexicon", self.config.interpreter.lexicon_path)):
            if path is None:
                continue
            for kind, title, cls in (
                    (N.PRIVATE_PATH_IN_SYNCED_FOLDER, "Private file in a cloud-synced folder",
                     vocab_review.synced_folder_class(path)),
                    (N.PRIVATE_PATH_IN_OTHER_GIT_TREE, "Private file in another git work tree",
                     vocab_review.git_tree_class(path))):
                if cls is not None:
                    self.alerter.event(f"EVENT:{kind}:{label}:{now.isoformat()}", kind, title,
                                       f"{kind} {label} {cls}", now)

    def _write_review_log(self, post: SourcePost, outcomes, decisions, at: datetime) -> None:
        """The owner's PRIVATE review log: one line per held action whose mapping decision carries
        vocabulary evidence. A failure raises an alert by code only and never stops the service;
        the words never reach the journal, a log, an alert or the heartbeat."""
        records = []
        for o in outcomes:
            d = decisions.get(o.action_id)
            evidence = d.vocab_evidence if d is not None else None
            if o.status in HELD_STATUSES and evidence is not None:
                records.append(review_record(
                    at=at, post_id=post.post_id, source_id=post.source_id,
                    revision=post.revision, action_id=o.action_id, family=d.family,
                    reason=d.reason, evidence=evidence))
        if not records:
            return
        try:
            for r in records:
                self.review_log.append(r)
        except Exception as exc:  # noqa: BLE001 - the private log never stops the service
            self.alerter.raise_("REVIEW_LOG:WRITE", N.REVIEW_LOG_WRITE_FAILED,
                                "Private review log not written",
                                f"{N.REVIEW_LOG_WRITE_FAILED} ({type(exc).__name__})", at)
            return
        self.alerter.sweep("REVIEW_LOG:", set(), at)

    def _confirmed_positions(self, ledger=None) -> dict[str, ConfirmedIdea]:
        """[interpreter] follow_confirmed_positions: the execution ledger as the interpreter may see it
        (read-only; the quantity moves only on broker fills). ``ledger``: a snapshot already read."""
        return {p.idea_id: ConfirmedIdea(side=p.position_side, quantity=p.quantity, status=p.status,
                                         single_contract=_single_contract_lot(p.contract, p.mapping_terms))
                for p in (self.coordinator.ledger() if ledger is None else ledger)}

    def _exit_report_records(self, post: SourcePost, interpreted, now: datetime):
        """[interpreter] follow_confirmed_positions. The exit reports this post makes of bot-held lots
        of ideas the publisher stated closed (after the post was decided and observed), as the new
        value of EXIT_REPORTS_KEY and one EXIT_REPORT_RECORDED row per report not yet recorded. Both
        are written with the signal, in its transaction; nothing is notified here. A post handled
        again (a retry after a failure, a duplicate delivery) records nothing twice, and one that
        failed before its signal was stored is recorded on its retry. No report is dropped. A report
        is certain for the lot only when all of these hold:
        * its clause referred to no idea of the publisher, or to the lot's own;
        * the month rule (``_report_month``; a lot whose family has a single contract names no month)
          reads NONE or OWN;
        * reading NONE and referring to no idea, it does not follow the publisher's stated close of
          another idea on the lot's asset and side, stated after the lot's idea's close and at or
          before the post (the report then most plausibly concerns that idea);
        * it was recorded for no other lot, unless it referred to this lot's own idea, or names, in a
          contract-month form, this lot's month and not another recorded lot's.
        Any other report is also listed as unmatched, with one reason: "idea" (it referred to another
        idea of the publisher: report -> that idea), "after" (it follows the close of another idea,
        as above: report -> the latest such idea), "other" (only other readable contract months),
        "shared" (the same clause was recorded for another lot too) or none listed (a month not
        matched to the lot's); the alert then says the report may concern the idea. Returns
        (None, None) when there is nothing new."""
        ledger = self.coordinator.ledger()             # one snapshot for both uses
        positions = {p.idea_id: p for p in ledger}
        held = self._confirmed_positions(ledger)
        lots = self.interpreter.reported_held_lots(post, interpreted, held)
        if not lots:
            return None, None
        clauses = {c.action_id: c.clause for c in interpreted.classifications}
        refs = {c.action_id: c.idea_reference for c in interpreted.classifications}
        months = {(action_id, idea_id): "NONE" if held[idea_id].single_contract
                  else _report_month(clauses.get(action_id), positions[idea_id].contract)
                  for action_id, idea_id in lots}
        state = self.store.get(EXIT_REPORTS_KEY) or {}
        events = []
        for action_id, idea_id in lots:
            p = positions[idea_id]
            month, ref = months[(action_id, idea_id)], refs.get(action_id)
            same_clause = [m for (a, i), m in months.items() if a == action_id and i != idea_id]
            report = f"{post.source_id}:{post.revision}:{action_id}"
            rec = state.setdefault(idea_id, {"reports": [], "first_at": now.isoformat()})
            if report in rec["reports"]:
                continue
            rec["reports"].append(report)
            later = (self._closed_after(idea_id, post.published_at)
                     if ref is None and month == "NONE" else None)
            if ref is not None and ref != idea_id:
                why = "idea"                               # it referred to another idea
            elif month in ("OTHER", "UNMATCHED"):
                why = month                                # another month, or one not matched
            elif later is not None:
                why = "after"                              # another idea's close was stated since
            elif ref is None and same_clause and (month != "OWN" or "OWN" in same_clause):
                why = "shared"                             # the clause was recorded for another lot too
            else:
                why = None                                 # certain for this lot
            if why is not None:                            # never dropped: it may concern this lot
                rec.setdefault("unmatched", []).append(report)
            if why == "idea":
                rec.setdefault("idea", {})[report] = ref
            elif why == "after":
                rec.setdefault("after", {})[report] = later
            elif why == "OTHER":
                rec.setdefault("other", []).append(report)
            elif why == "shared":
                rec.setdefault("shared", []).append(report)
            events.append((EXIT_REPORT_RECORDED, {
                "idea_id": idea_id, "source_id": post.source_id, "revision": post.revision,
                "action_id": action_id, "quantity": p.quantity}))
        if not events:
            return None, None
        return {EXIT_REPORTS_KEY: state}, events

    def _closed_after(self, idea_id: str, as_of: datetime) -> str | None:
        """Read-only, from the publisher's book as the interpreter keeps it: the latest idea other than
        ``idea_id`` on its asset and side whose close the publisher stated after ``idea_id``'s close
        and at or before ``as_of``, or None (also when ``idea_id`` is not in the book or not closed)."""
        book = self.interpreter.context
        own = book.ideas.get(idea_id)
        if own is None or own.closed_at is None:
            return None
        later = [i for i in book.stated_closed_ideas(own.asset, as_of, own.side)
                 if i.idea_id != idea_id and i.closed_at > own.closed_at]
        return max(later, key=lambda i: (i.closed_at, i.idea_id)).idea_id if later else None

    def _run_exit_report_check(self, now: datetime) -> None:
        """The per-cycle check, contained: a failure never stops the cycle. Each failure has its own
        deduplicated EXIT_REPORT_CHECK_FAILED alert, open while it lasts and re-notified on the usual
        ``realert_seconds`` schedule: one per failing lot (``_check_exit_reports`` returns them; every
        other lot was handled as usual in the same cycle), one when the check fails as a whole, and one
        when it fails in its shared resolution step. Each says what fails, its error type and how many
        recorded reports wait. A lot that starts failing while another already fails opens its own
        alert, so it is notified and journaled at once. Each alert is journaled when it opens and when
        it resolves (the first cycle in which that failure is gone; its idea id or scope), never per
        cycle. A failure as a whole evaluates no lot, so the alerts of lots that were failing stay open
        through it."""
        try:
            failed, whole = self._check_exit_reports(now) or [], None
        except Exception as exc:  # noqa: BLE001 - surfaced below; the next cycle tries again
            failed, whole = [], exc
        try:
            opened = {a["key"] for a in self.store.open_alerts_under(EXIT_REPORT_CHECK_PREFIX)}
        except Exception:  # noqa: BLE001 - the runtime store itself is failing: other alerts say so
            return
        if not failed and whole is None and not opened:
            return                                       # the usual cycle: one read, no write
        now_failing: dict[str, tuple[str | None, Exception, str]] = {}
        if whole is not None:
            now_failing[EXIT_REPORT_CHECK_KEY] = (None, whole, "WHOLE")
        for idea_id, exc in failed:
            if idea_id is None:
                now_failing[EXIT_REPORT_CHECK_RESOLVING_KEY] = (None, exc, "RESOLVING")
            else:
                now_failing[f"{EXIT_REPORT_CHECK_LOT_PREFIX}{idea_id}"] = (idea_id, exc, "LOT")
        waiting = self._waiting_reports() if now_failing else None
        for key, (idea_id, exc, scope) in now_failing.items():
            try:                                         # each failure alert on its own
                self.alerter.raise_(key, N.EXIT_REPORT_CHECK_FAILED, "Exit-report check failing",
                                    exit_report_check_text(scope, idea_id, exc, waiting), now)
                if key not in opened:                    # journaled once its alert is open
                    self.store.event(now, N.EXIT_REPORT_CHECK_FAILED, error=_safe_error(exc),
                                     **({"idea_id": idea_id} if idea_id else {"scope": scope}))
            except Exception:  # noqa: BLE001, S112 - the runtime store itself is failing
                continue
        keep = set(now_failing) | (opened if whole is not None else set())
        try:
            for key in sorted(self.alerter.sweep(EXIT_REPORT_CHECK_PREFIX, keep, now)):
                if key.startswith(EXIT_REPORT_CHECK_LOT_PREFIX):
                    which = {"idea_id": key[len(EXIT_REPORT_CHECK_LOT_PREFIX):]}
                else:
                    which = {"scope": {EXIT_REPORT_CHECK_KEY: "WHOLE",
                                       EXIT_REPORT_CHECK_RESOLVING_KEY: "RESOLVING"}.get(key, key)}
                self.store.event(now, "EXIT_REPORT_CHECK_RECOVERED", **which)
        except Exception:  # noqa: BLE001, S110 - the runtime store itself is failing: other alerts say so
            pass

    def _waiting_reports(self) -> dict[str, int] | None:
        """The number of recorded reports per lot, or None when the stored value cannot be read."""
        try:
            state = self.store.get(EXIT_REPORTS_KEY) or {}
            return {i: len(r.get("reports", ())) for i, r in state.items()}
        except Exception:  # noqa: BLE001 - the stored reports may be what is broken
            return None

    def _check_exit_reports(self, now: datetime) -> list[tuple[str, Exception]]:
        """Every cycle, the one place that opens, refreshes and resolves EXIT_REPORTED_POSITION_STILL_HELD,
        from stored state only (EXIT_REPORTS_KEY and the alerts table):
        * a recorded report whose lot the ledger still holds opens the alert once (switch on); an
          alert not yet accepted by a channel is delivered again; an alert already notified is never
          notified again (no re-alert), but its text is rebuilt from the ledger as it is now and
          stored without a notification when it changed;
        * once the ledger no longer holds the lot, the record is dropped and the alert resolves.
        With the switch off no alert is opened; one left open from before is still refreshed and
        resolved. With nothing recorded and no such alert open it reads two rows and writes nothing.
        Returns the failures: (idea id, error) for a lot that could not be evaluated (its alert is
        kept as it is), and (None, error) when the shared resolution step failed (resolving the alerts
        of flat lots, then storing the state without their records: a failure keeps those records);
        every lot still held was handled before it."""
        state = self.store.get(EXIT_REPORTS_KEY) or {}
        opened = {a["key"]: a for a in self.store.open_alerts_under(EXIT_REPORT_ALERT_PREFIX)}
        if not state and not opened:
            return []
        ledger = self.coordinator.ledger()
        positions = {p.idea_id: p for p in ledger}
        held = self._confirmed_positions(ledger)
        follow = self.config.interpreter.follow_confirmed_positions
        keep: set[str] = set()
        ideas = sorted(set(state) | {k[len(EXIT_REPORT_ALERT_PREFIX):] for k in opened})
        changed = False
        failed: list[tuple[str, Exception]] = []
        for idea_id in ideas:
            key = f"{EXIT_REPORT_ALERT_PREFIX}{idea_id}"
            try:
                p = positions.get(idea_id)
                if p is None or p.quantity <= 0:
                    changed = state.pop(idea_id, None) is not None or changed
                    continue
                alert = opened.get(key)
                if alert is None and not follow:
                    continue                             # the switch is off: nothing new opens
                keep.add(key)
                idea = self.interpreter.context.ideas.get(idea_id)
                detail = exit_report_detail(p, state.get(idea_id),
                                            self.interpreter.lot_reach(idea_id, held, now),
                                            asset=idea.asset if idea is not None else None)
                if alert is None or alert["last_notified_at"] is None:
                    self.alerter.raise_(key, N.EXIT_REPORTED_POSITION_STILL_HELD, EXIT_REPORT_ALERT_TITLE,
                                        detail, now)
                elif alert["detail"] != detail:
                    self.store.open_alert(key, N.EXIT_REPORTED_POSITION_STILL_HELD, detail, now)
            except Exception as exc:  # noqa: BLE001 - this lot only; reported by _run_exit_report_check
                keep.add(key)                            # never resolve what could not be evaluated
                failed.append((idea_id, exc))
        try:                       # resolve first: a failure here keeps the flat lots' records too
            self.alerter.sweep(EXIT_REPORT_ALERT_PREFIX, keep, now)
            if changed:
                self.store.put(EXIT_REPORTS_KEY, state, now)
        except Exception as exc:  # noqa: BLE001 - the resolution step; reported by _run_exit_report_check
            failed.append((None, exc))
        return failed

    def _held_contracts(self) -> dict[str, ContractRef]:
        """Each open follower idea's contract: a follow-up acts on its own idea's contract."""
        out = {}
        for p in self.coordinator.ledger():
            if p.contract and p.status in ("OPEN", "PENDING"):
                out[p.idea_id] = ContractRef.model_validate_json(p.contract)
        return out

    def _recorded_mappings(self) -> dict[str, FamilyMapping]:
        """The mapping entry each open idea was opened under (approval governs new exposure only:
        its exits and protective amendments keep working if the family loses approval)."""
        out = {}
        for p in self.coordinator.ledger():
            if p.mapping_terms and p.status in ("OPEN", "PENDING"):
                try:
                    out[p.idea_id] = FamilyMapping.model_validate_json(p.mapping_terms)
                except ValueError:  # unreadable terms: the idea's exits HOLD as before
                    continue
        return out

    def _record_idea_mappings(
        self, source_id: str, parsed: ParsedPost, decisions: list[MappingDecision]
    ) -> None:
        """Record on each idea opened by this post the version-2 entry it was opened under."""
        by_id = {a.action_id: a for a in parsed.actions}
        store = self.coordinator.store
        for d in decisions:
            a = by_id.get(d.action_id)
            entry = self.mapping.entries.get(d.family or "")
            if d.status != "SUPPORTED" or a is None or a.action != Action.OPEN \
                    or not isinstance(entry, FamilyMapping):
                continue
            idea_id = f"{source_id}:{a.action_id}"
            pos = store.position(idea_id)
            if pos is not None and pos.mapping_terms is None:
                store.update_position(idea_id, self.clock(),
                                      mapping_terms=entry.model_dump_json(
                                          exclude=entry.unset_risk_fields()))

    def _gate_quotes(
        self,
        parsed: ParsedPost,
        decisions: list[MappingDecision],
        now: datetime | None = None,
        recorded: dict[str, FamilyMapping] | None = None,
    ) -> dict[str, Quote]:
        """The broker's own quote for every instrument the mapping policy lets through. A missing or
        unusable quote is simply absent; the gateway then blocks with QUOTE_UNAVAILABLE. A mapped
        family gets a ``MappedQuote``: its terms and both legs (the gateway decides on them)."""
        now = now or self.clock()
        supported = {d.action_id: d for d in decisions if d.status == "SUPPORTED"}
        quotes: dict[str, Quote] = {}
        for a in parsed.actions:
            d = supported.get(a.action_id)
            if d is None or a.instrument is None:
                continue
            if d.mapped:
                key = a.instrument.quote_key
                if key not in quotes:
                    if d.under_revoked_mapping:  # the idea's own recorded terms, exits only
                        entry, exits_only = (recorded or {})[a.idea_reference], True
                    else:
                        entry, exits_only = self.mapping.entries[d.family], False
                    quotes[key] = self._mapped_quote(entry, a.instrument, now,
                                                     exits_only=exits_only)
                if d.entry_anchor is not None:
                    # The anchor the mapping policy accepted for this action (REFERENCE_AS_COLLAR):
                    # the gateway compares it with the live price in its own series.
                    q = quotes[key]
                    quotes[key] = q.model_copy(update={"entry_anchors": {
                        **q.entry_anchors, a.action_id: Decimal(d.entry_anchor)}})
                continue
            symbol = a.instrument.symbol
            if symbol in quotes:
                continue
            try:
                q = self.broker.quote(self.broker.resolve(a.instrument))
            except BrokerError:
                continue
            if q.quality == QuoteQuality.UNAVAILABLE or q.bid is None or q.ask is None:
                continue
            quotes[symbol] = Quote(symbol=symbol, bid=q.bid, ask=q.ask, observed_at=q.received_at)
        return quotes

    def _mapped_quote(
        self, entry: FamilyMapping, instrument, now: datetime, *, exits_only: bool = False
    ) -> MappedQuote:
        """Resolve the execution and reference contracts and read both quotes. Nothing is dropped:
        a contract that does not resolve, a missing quote or a specification that differs from the
        approved entry is carried in the terms, and the gateway holds on it."""
        contract = reference = None
        problems: list[str] = []
        try:
            contract = self.broker.resolve(instrument)
        except BrokerError:
            pass
        ref_instrument = entry.reference_instrument()
        if entry.basis in ("BASIS_SHIFT", "REFERENCE_TRIGGER") and ref_instrument is not None:
            try:
                reference = self.broker.resolve(ref_instrument)
            except BrokerError:
                pass
        elif entry.basis == "DIRECT":
            reference = contract
        terms = entry.terms(instrument, contract, reference, problems, exits_only=exits_only)
        bid = ask = bid_at = ask_at = None
        quality, observed = QuoteQuality.UNAVAILABLE.value, now
        if contract is not None:
            try:
                q = self.broker.quote(contract)
                bid, ask, quality, observed = q.bid, q.ask, q.quality.value, q.received_at
                bid_at, ask_at = q.bid_at, q.ask_at
            except BrokerError:
                pass
        if bid is None or ask is None:
            bid = ask = Decimal(0)
            quality = QuoteQuality.UNAVAILABLE.value
        leg = None
        if reference is not None and entry.basis != "DIRECT":
            rq = reference_quote(self.broker, reference, now)
            leg = LegQuote(contract_key=reference.contract_key, bid=rq.bid, ask=rq.ask,
                           last=rq.last, observed_at=rq.received_at, quality=rq.quality.value,
                           # Freshness only from the series' own update time (None: HOLD).
                           updated_at=rq.updated_at, bid_at=rq.bid_at, ask_at=rq.ask_at)
        return MappedQuote(symbol=instrument.symbol, bid=bid, ask=ask, observed_at=observed,
                           quality=quality, terms=terms, reference=leg, bid_at=bid_at,
                           ask_at=ask_at)

    def _check_roll_windows(self, now: datetime) -> None:
        """A follower position in a contract inside its roll window is flagged (alert and
        notification) for a human to flatten or roll by a new instruction. The service never
        sends an order the gateway did not approve from a publisher action."""
        keep: set[str] = set()
        for p in self.coordinator.ledger():
            if p.quantity <= 0 or not p.contract:
                continue
            contract = ContractRef.model_validate_json(p.contract)
            entry = self.mapping.entry_for_contract(contract)
            if entry is None and p.mapping_terms:  # a family that lost its entry: recorded terms
                try:
                    entry = FamilyMapping.model_validate_json(p.mapping_terms)
                except ValueError:
                    entry = None
            if entry is None or entry.roll is None or not contract.expiry:
                continue
            month = contract.expiry[:6]
            roll = next((c.roll_date for c in entry.contracts if c.month == month), None)
            if roll is None:
                continue
            terms = entry.terms(
                Instrument(asset_class=contract.asset_class, symbol=contract.symbol,
                           futures_contract=month), contract, None)
            if not in_roll_window(terms, now):
                continue
            key = f"ROLL:{p.idea_id}"
            keep.add(key)
            detail = (
                f"{p.idea_id} holds {p.quantity} {contract.contract_key}; roll date {roll}, "
                f"{entry.roll.business_days_before} business days before it the position must be "
                "flattened (never held into a delivery window)"
            )
            if self.alerter.raise_(key, ROLL_DUE, "Contract inside its roll window", detail, now):
                self.store.event(now, ROLL_DUE, idea_id=p.idea_id, contract=contract.contract_key)
        self.alerter.sweep("ROLL:", keep, now)

    def _refresh_runtime_exceptions(self, now: datetime) -> None:
        """A signal held as UNRESOLVED is closed once its intent's outcome is known."""
        for e in self.store.exceptions(open_only=True):
            if e["kind"] != "SIGNAL_UNRESOLVED" or not e["order_ref"]:
                continue
            intent = self.coordinator.intent(e["order_ref"])
            if intent is not None and intent.state not in UNRESOLVED_STATES:
                self.store.resolve_exception(e["id"], now, f"intent {intent.state.value}")

    def _settle_working_rows(self, now: datetime) -> None:
        """A journal row written WORKING (a resting order) shows the outcome its intent shows now,
        read from the execution store (durable, so also after a restart): a fill reads EXECUTED,
        a cancel with nothing filled CANCELLED with the intent's public reasons (for example
        ENTRY_EXPIRED_UNFILLED or ENTRY_CANCELLED_BEFORE_FILL). A cancel after a partial fill reads
        EXECUTED with ENTRY_REMAINDER_CANCELLED; the remainder's reasons are in the event. While a
        cancel is not confirmed the intent is still WORKING, and so is the row. A settled row
        follows its intent if that changes again (an operator settlement the broker contradicts):
        back to WORKING, then to the new outcome; each change is journaled with the row in one
        transaction. Display only: nothing is sent."""
        ex = self.coordinator.store
        rows = self.store.settleable_signal_actions()
        if not rows:
            return
        intents = {i.order_ref: i for i in ex.intents()}
        for row in rows:
            intent = intents.get(row["order_ref"])
            if intent is None:
                continue
            filled = ex.filled_quantity(intent.order_ref)
            target = _row_outcome(intent, filled)
            if target is None and row["settled_state"] is None:
                continue  # still WORKING, as written
            base = [r for r in row["reasons"] if r not in row["settled_reasons"]]
            if target is None:
                status, added, state, detail = "WORKING", [], None, {}
            else:
                status, extra, detail = target
                added = [r for r in dict.fromkeys(extra) if r not in base]
                state = intent.state.value
            reasons = base + added
            if (status, reasons, state) == (row["status"], row["reasons"], row["settled_state"]):
                continue
            self.store.settle_signal_action(
                row["seq"], row["action_id"], expect=row["status"], status=status,
                reasons=reasons, settled_state=state, settled_reasons=added, at=now,
                detail={"order_ref": intent.order_ref, "intent_state": intent.state.value,
                        "filled": filled, "quantity": intent.quantity, **detail})

    def _reconcile(self, report: CycleReport) -> None:
        now = self.clock()
        rec = self.coordinator.reconcile(now)
        self.last_reconciliation = rec
        unreadable = any(d.kind == DiscrepancyKind.BROKER_UNREADABLE for d in rec.discrepancies)
        if unreadable:
            detail = next(d.detail for d in rec.discrepancies)
            self._failure("broker", BrokerError(detail), now)
        report.reconciliation_clean = rec.clean
        report.unexplained = [d.kind.value for d in rec.blocking]
        if self.paper and not unreadable:
            self._paper_reconcile(now, report)
            P.record_reconciliation(self, rec, now)  # paper-portfolio-1's count (else nothing)
        keep_recon: set[str] = set()
        # An explained safety discrepancy already alerts through its exception (below).
        for d in rec.unexplained:
            if d.kind == DiscrepancyKind.BROKER_UNREADABLE:
                continue
            key = f"RECON:{d.kind.value}:{d.symbol}:{d.idea_id}:{d.order_ref}"
            keep_recon.add(key)
            kind = {
                DiscrepancyKind.INTENT_STUCK_UNRESOLVED: N.STUCK_INTENT,
                DiscrepancyKind.POSITION_WITHOUT_PROTECTIVE_STOP: N.UNPROTECTED_POSITION,
            }.get(d.kind, N.RECONCILIATION_DISCREPANCY)
            self.alerter.raise_(
                key,
                kind,
                d.kind.value.replace("_", " ").capitalize(),
                f"{d.symbol or '-'} idea {d.idea_id or '-'} ref {d.order_ref or '-'}: {d.detail}",
                now,
            )
        if not unreadable:
            self.alerter.sweep("RECON:", keep_recon, now)
        snapshot: dict = {"at": now.isoformat(), "account": rec.account}
        if not unreadable:
            try:
                snapshot["positions"] = [p.model_dump(mode="json") for p in self.broker.positions()]
                snapshot["open_orders"] = [
                    o.model_dump(mode="json") for o in self.broker.open_orders()
                ]
            except Exception as exc:  # noqa: BLE001
                snapshot["error"] = _safe_error(exc)
        self.store.put("broker_snapshot", snapshot, now)
        self.store.put(
            "reconciliation",
            {
                "at": now.isoformat(),
                "clean": rec.clean,
                "account": rec.account,
                "ledger_ideas_open": rec.ledger_ideas_open,
                "broker_positions": rec.broker_positions,
                "broker_open_orders": rec.broker_open_orders,
                "discrepancies": [d.model_dump(mode="json") for d in rec.discrepancies],
            },
            now,
        )

    # ================================================================== alerts

    def _raise_alerts(self, now: datetime, report: CycleReport) -> None:
        """Every state that needs a human, derived from the stores at the end of every cycle (also
        when the broker is down), so an alert goes out in the cycle that caused it. See
        runtime/alerts.py for the de-duplication and re-alert rule."""
        ex = self.coordinator.store
        open_exc = ex.exceptions(open_only=True)
        self.alerter.retry_undelivered(now)  # one-off events no channel accepted yet (note c)
        # 1. Entries and adds of unknown outcome: at once, not after the settle or stuck period.
        keep: set[str] = set()
        unknown_refs = set()
        for i in ex.intents(UNRESOLVED_STATES):
            if i.action not in (Action.OPEN, Action.ADD):
                continue
            unknown_refs.add(i.order_ref)
            key = f"UNKNOWN_ENTRY:{i.order_ref}"
            keep.add(key)
            self.alerter.raise_(
                key, N.ENTRY_UNKNOWN_OUTCOME, "Entry of unknown outcome",
                f"{i.action.value} ref {i.order_ref} idea {i.idea_id} {i.contract_key or i.symbol}"
                f": {i.state.value}, {i.attempts} submission(s); never resent, new exposure in "
                "this contract blocked; check the broker and settle it",
                now,
            )
        self.alerter.sweep("UNKNOWN_ENTRY:", keep, now)
        # 2. Unprotected or unverified positions.
        keep = set()
        for e in open_exc:
            if e.kind not in (EXEC_UNPROTECTED, PROTECTION_UNVERIFIED):
                continue
            key = f"UNPROTECTED:{e.idea_id}"
            keep.add(key)
            self.alerter.raise_(key, N.UNPROTECTED_POSITION, "Position without confirmed stop",
                                f"{e.idea_id}: {e.kind}: {e.detail}", now)
        self.alerter.sweep("UNPROTECTED:", keep, now)
        # 3. Every other open execution exception (reversal, refused exits, settlements, ...).
        keep = set()
        for e in open_exc:
            if e.kind in SEPARATELY_ALERTED:
                continue
            kind = EXCEPTION_ALERT_KIND.get(e.kind, N.EXECUTION_EXCEPTION)
            if kind == N.ENTRY_UNKNOWN_OUTCOME and e.order_ref in unknown_refs:
                continue  # already alerted under UNKNOWN_ENTRY for the same intent
            key = f"EXC:{e.id}"
            keep.add(key)
            self.alerter.raise_(key, kind, e.kind.replace("_", " ").capitalize(),
                                f"exception {e.id} {e.kind} idea {e.idea_id or '-'} ref "
                                f"{e.order_ref or '-'}: {e.detail[:300]}", now)
        self.alerter.sweep("EXC:", keep, now)
        # 4. Broker state unknown (a read failed inside the coordinator) or a session to resync.
        #    While the probe itself fails, FAILURE:broker already says so (one alert, not three).
        keep = set()
        state = [e for e in open_exc if e.kind in (BROKER_STATE_UNKNOWN, BROKER_RECONNECT_PENDING)]
        if state and self.health["broker"].consecutive_failures == 0:
            keep.add("BROKER:STATE")
            self.alerter.raise_(
                "BROKER:STATE", N.BROKER_FAILURE, "Broker state not verified",
                "; ".join(f"{e.kind}: {e.detail[:200]}" for e in state), now,
            )
        session = session_state(self.store)
        changed = P.lockout_alert(self, session) if session["state"] == LOCKED_OUT else None
        if changed is not None:  # the owner's C12 (paper-portfolio-1): a changed contract id
            keep.add(changed[0])
            self.alerter.raise_(*changed, now)
        elif session["state"] == LOCKED_OUT:
            keep.add("BROKER:IDENTITY")
            self.alerter.raise_(
                "BROKER:IDENTITY", N.BROKER_IDENTITY_MISMATCH, "Broker identity lockout",
                f"{session.get('reason')}: nothing is placed or amended any more; the paper "
                "binding still reads and cancels to secure the exits (a sold exit's sibling, an "
                "entry past its deadline). No operator tool runs in paper mode, so the lockout "
                "cannot be cleared: put the account right in TWS, stop the service and end the "
                "session (docs/RUNTIME.md, paper mode)" if self.paper else
                f"{session.get('reason')}: the service no longer touches the broker and the halt "
                "is engaged; clear the lockout once the expected account is connected", now,
            )
        self.alerter.sweep("BROKER:", keep, now)
        # 5. Exits and amendments the gateway or the coordinator refused (halted ones are
        #    notified at once as HALTED_ACTION_REFUSED). In a DELIVERY SESSION only (paper mode
        #    on the collector's delivery file, where every post of the publisher arrives; A9 as
        #    the reviews of 6c6dcdf and 2fece86 ask): each refusal is classified ONCE, the first
        #    time the session can place it (_exception_family), from the ledger at that moment.
        #    One of a family the ledger holds keeps today's key and schedule under its own title,
        #    fixed then; one judged quiet (an asset the mapping ties to no family it carries, or
        #    a carried family the ledger did not hold then, no opening of the bot's working) is
        #    told ONCE (EXIT_REFUSED_NOT_HELD) and never re-sent (its exception stays in the
        #    journal and on the Execution page). One the session cannot place (DLV7 to DLV10: a
        #    family it cannot tell, a held share's terms missing or unreadable, an opening that
        #    may still fill or whose fill is not yet applied) keeps the common title and is
        #    re-sent: never classified while so, never stored. Every other session: as before.
        keep = set()
        delivery = self._delivery_session
        held = self._held_families() if delivery else {}
        classified = dict(self.store.get(EXIT_REFUSED_CLASSIFIED_KEY, {}) or {}) if delivery \
            else {}
        newly = False
        for e in self.store.exceptions(open_only=True):
            action = (e["detail"] or "").split(" ", 1)[0]
            if e["kind"] in REFUSED_SIGNAL_KINDS and action in ("REDUCE", "CLOSE", "MODIFY"):
                key = f"EXIT_REFUSED:{e['id']}"
                message = (f"held signal {e['id']} {e['kind']} {action} source {e['source_id']} "
                           f"r{e['revision']} {e['action_id']} ref {e['order_ref'] or '-'}: "
                           f"{', '.join(e['reasons'])}")
                title = "Exit or amendment not executed"
                if delivery:
                    family, unresolved = self._exception_family(e)
                    # an unresolved family: the common title, re-sent; a stored mark (an old
                    # store's NOT_HELD included) is not honoured for it, except while an opening
                    # may still fill or its fill is not yet applied (DLV9, DLV10): a refusal
                    # classified before that opening began keeps its class (first sight, A9: its
                    # post came before the opening's, so it cannot concern it)
                    fixed = classified.get(str(e["id"])) if unresolved in _KEEPS_A_STORED_CLASS \
                        else None
                    if fixed is None and not unresolved:  # first seen: classified, for good
                        fixed = (f"HELD FAMILY: exit or amendment of {family} (you hold "
                                 f"{held[family]}) not executed" if family in held
                                 else EXIT_REFUSED_NOT_HELD_MARK)
                        classified[str(e["id"])], newly = fixed, True
                        if fixed == EXIT_REFUSED_NOT_HELD_MARK:
                            self.alerter.event(
                                f"EVENT:EXIT_NOT_HELD:{e['id']}", N.EXIT_REFUSED_NOT_HELD,
                                "Exit or amendment not executed (a family not held; told once)",
                                f"{message}. This session holds no share of its family: told "
                                "once, never re-sent; its exception stays in the journal and on "
                                "the Execution page", now)
                    if fixed == EXIT_REFUSED_NOT_HELD_MARK:
                        continue
                    if fixed is not None:
                        title = fixed
                keep.add(key)
                self.alerter.raise_(key, N.EXIT_REFUSED, title, message, now)
        if newly:
            self.store.put(EXIT_REFUSED_CLASSIFIED_KEY, classified, now)
        self.alerter.sweep("EXIT_REFUSED:", keep, now)
        # 6. Open positions whose family lost its approval (exits and protection only).
        keep = set()
        for p in self.coordinator.ledger():
            if p.quantity <= 0 or not p.mapping_terms:
                continue
            try:
                family = FamilyMapping.model_validate_json(p.mapping_terms).family
            except ValueError:
                family = None
            entry = self.mapping.entries.get(family or "")
            if family is not None and (entry is None or not entry.executable):
                key = f"REVOKED:{p.idea_id}"
                keep.add(key)
                self.alerter.raise_(
                    key, N.MAPPING_REVOKED_OPEN_POSITION, "Open position under a withdrawn mapping",
                    f"{p.idea_id} holds {p.quantity} {p.contract_key}; family {family} is no "
                    "longer approved: it can be reduced, closed and protected, never added to",
                    now,
                )
        self.alerter.sweep("REVOKED:", keep, now)
        # 7. The source cursor not advancing while the publisher is expected to post.
        keep = set()
        stall = self.config.service.source_stall_after_seconds
        changed = self.store.get("cursor_changed_at")
        if stall and changed and in_activity_window(self.config.service.activity_window_utc, now):
            quiet = (now - datetime.fromisoformat(changed)).total_seconds()
            if quiet >= stall:
                keep.add("SOURCE:STALLED")
                self.alerter.raise_(
                    "SOURCE:STALLED", N.SOURCE_STALLED, "Source cursor not advancing",
                    f"{self.source.name} cursor {self.source.cursor()} unchanged for {quiet:.0f} s "
                    "inside the expected activity window", now,
                )
        self.alerter.sweep("SOURCE:", keep, now)
        # 8. Paper mode's HALT (an exit sold and its sibling not confirmed cancelled): names the
        #    order and says to cancel it in TWS at once; open until the owner clears the marker.
        if self.paper:
            keep = set()
            text = self.broker.halted()
            if text is not None:
                keep.add("PAPER:HALT")
                self.alerter.raise_("PAPER:HALT", N.PAPER_HALT,
                                    "PAPER SESSION HALTED: act in TWS at once", text, now)
                retry = self.broker.halt_retry()  # the narrow retry's end, kept while halted
                if retry is not None and retry["outcome"]:
                    keep.add("PAPER:HALT_RETRY")
                    self.alerter.raise_("PAPER:HALT_RETRY", *_retry_alert(retry), now)
            unwritten = self.store.get(PAPER_RECORD_KEY)
            if unwritten:
                keep.add("PAPER:RECORD")
                self.alerter.raise_(
                    "PAPER:RECORD", N.PAPER_SENT_RECORD_NOT_WRITTEN,
                    "PAPER: the record of what was sent is not written",
                    f"{unwritten['detail']}. After a restart the exits it lacks are reported "
                    "unprotected and their sibling is not secured by the product: do not restart "
                    "while a share is held, and watch the exits in TWS", now)
            self.alerter.sweep("PAPER:", keep, now)
        # 9. The conditions the source itself names (only a source with ``alert_conditions``).
        self._raise_source_conditions(now)

    def _held_families(self) -> dict[str, str]:
        """A delivery session, step 5 (A9): the mapping family of each position the ledger holds
        (quantity above zero, its recorded mapping terms, as step 6 reads them) and its contract."""
        out = {}
        for p in self.coordinator.ledger():
            if p.quantity <= 0 or not p.mapping_terms:
                continue
            try:
                family = FamilyMapping.model_validate_json(p.mapping_terms).family
            except ValueError:
                continue
            out[family] = p.contract_key or "-"
        return out

    def _exception_family(self, e: dict) -> tuple[str | None, str | None]:
        """A delivery session, step 5: the family of a held signal's action (family level: an
        idea-level test would need the action's idea journaled), and why it is UNRESOLVED, or
        None when it is resolved (DLV7: the cautious side, the runtime reviewer's finding).

        Resolved, so step 5 may compare it with the ledger:
        - the journal row's mapping family is one the mapping carries (``self.mapping.entries``),
          every position the ledger holds (quantity above zero) has readable mapping terms, no
          opening works and every filled opening's fills are in the ledger;
        - the mapping placed the action in no family (no family recorded, or only the asset it
          looked up with ``SOURCE_ASSET_NOT_MAPPED``) and its asset names no family the mapping
          carries: no held share is possible, since the session holds only carried families.
        Unresolved (the common title, re-sent, never told once as not held):
        - NOTHING_RECORDED: no journal row, or one with neither a family nor an asset;
        - HELD_TERMS_UNREADABLE (DLV8, the runtime reviewer's R1): a family the mapping carries
          while a position the ledger holds has mapping terms missing or unreadable (the
          positions ``_held_families`` skips: their family cannot be told). The terms are written
          after the opening's write-ahead (``_record_idea_mappings``), so a crash or an exception
          between the two leaves such a position until its post is handled again; the refusal is
          classified once the terms can be read;
        - OPENING_WORKING (DLV9, the delivery reviewer's 3(a)): a family the mapping carries while
          an opening or add the coordinator sent may still fill (its intent RECORDED, UNRESOLVED
          or WORKING, ``_OPENING_MAY_FILL``; a fill not yet applied leaves it WORKING): a close or
          amendment of that idea can be refused meanwhile (its entry's cancel unconfirmed, a
          close the gateway holds before binding it, a post-level source block), and the share
          may then be held. Any working opening counts, whatever its family: only a SUPPORTED
          decision reaches the coordinator, so every opening is of a carried family. The refusal
          is classified once none works;
        - OPENING_FILL_UNAPPLIED (DLV10, the delivery reviewer's C2): a family the mapping carries
          while an opening or add is FILLED by its broker status but the fills the store holds
          for it are below its quantity: the sync reads the executions before the orders, so an
          order filled between the two reads (or reported Filled before its execution) is FILLED
          with its share not yet in the ledger until the next sync applies it. Ends on its own;
          one share: a CANCELLED opening is unfilled; several shares: not covered here;
        - FAMILY_NOT_CARRIED: a family recorded for any other reason (an exit bound to an open
          idea's recorded family) that the mapping does not carry;
        - ASSET_NAMES_A_CARRIED_FAMILY: placed in no family while its asset is one of the names
          the mapping ties to a family it carries (``MappingPolicy.vocabulary`` for the carried
          families only: the family's code, its reference and traded symbols, its other roots,
          its aliases and the private lexicon's filed under it, its key in any case and with or
          without ".OPT"; DLV8: a lexicon alias of a family the mapping does not carry is not one
          of them), compared case-insensitively on whole tokens;
        - NAMES_UNREADABLE: placed in no family while a carried family's reference or traded
          symbol cannot be read: every such asset, for the whole session."""
        row = next((a for a in (self.store.signal_actions(e["signal_seq"])
                                if e.get("signal_seq") else ())
                    if a["action_id"] == e["action_id"]), None)
        if row is None or not (row["mapping_family"] or row["asset"]):
            return None, EXIT_FAMILY_NOTHING_RECORDED
        carried = self.mapping.entries
        recorded = row["mapping_family"]
        if recorded in carried:
            for p in self.coordinator.ledger():
                if p.quantity <= 0:
                    continue
                try:  # as _held_families reads them: missing terms are unreadable too
                    FamilyMapping.model_validate_json(p.mapping_terms or "")
                except ValueError:
                    return recorded, EXIT_FAMILY_HELD_TERMS_UNREADABLE
            if any(i.action in (Action.OPEN, Action.ADD)
                   for i in self.coordinator.store.intents(_OPENING_MAY_FILL)):
                return recorded, EXIT_FAMILY_OPENING_WORKING
            store = self.coordinator.store  # DLV10: FILLED by its status, its share not applied
            if any(i.action in (Action.OPEN, Action.ADD)
                   and store.filled_quantity(i.order_ref) < i.quantity
                   for i in store.intents(frozenset({IntentState.FILLED}))):
                return recorded, EXIT_FAMILY_OPENING_FILL_UNAPPLIED
            return recorded, None
        if recorded and row["mapping_reason"] != _NOT_MAPPED_REASON:
            return recorded, EXIT_FAMILY_NOT_CARRIED
        asset = row["asset"] or recorded
        try:
            readable = all(m.reference is not None and m.execution is not None
                           if isinstance(m, FamilyMapping) else bool(m.broker_symbol)
                           for m in carried.values())
            # the carried families' names only (DLV8); a key compared in any case and with or
            # without its ".OPT" (DLV9: the lexicon's keys are not checked against the mapping)
            ours = {f.casefold().removesuffix(".opt") for f in carried}
            names = [re.findall(r"[0-9a-z&]+", n.casefold())
                     for family, (codes, aliases) in self.mapping.vocabulary().items()
                     if family.casefold().removesuffix(".opt") in ours
                     for n in (*codes, *aliases)] if readable else None
        except Exception:  # noqa: BLE001 - a name that cannot be read: the cautious side
            names = None
        if names is None:
            return asset, EXIT_FAMILY_NAMES_UNREADABLE
        words = re.findall(r"[0-9a-z&]+", asset.casefold())
        if any(n and words[i:i + len(n)] == n for n in names
               for i in range(len(words) - len(n) + 1)):
            return asset, EXIT_FAMILY_NAMES_A_CARRIED_FAMILY
        return asset, None

    def _raise_source_conditions(self, now: datetime) -> None:
        """A source that defines ``alert_conditions()`` (key -> (kind, title, message), the
        conditions true at its last poll) has each raised under ``SOURCE_CONDITION_PREFIX`` +
        key, on the usual schedule, and resolved once it no longer names it. Such a source may
        also define ``alert_events()`` (one-off facts, each (key, kind, title, message)): each is
        notified once (``Alerter.event``, key ``EVENT:`` + ``SOURCE_CONDITION_PREFIX`` + key;
        retried while no channel accepts it), and only then is the source told which it may
        forget (``alert_events_written``, when it defines it; F6, the review of 6c6dcdf), so a
        failure in between hands them out again rather than losing them. Only the
        collector's delivery file defines them (``runtime.sources.DeliveryFileSource``): for every
        other source this returns at once and nothing is raised, notified or resolved."""
        conditions = getattr(self.source, "alert_conditions", None)
        if conditions is None:
            return
        keep = set()
        for key, (kind, title, message) in conditions().items():
            keep.add(SOURCE_CONDITION_PREFIX + key)
            self.alerter.raise_(SOURCE_CONDITION_PREFIX + key, kind, title, message, now)
        self.alerter.sweep(SOURCE_CONDITION_PREFIX, keep, now)
        events = getattr(self.source, "alert_events", None)
        taken = list(events()) if events is not None else []
        for key, kind, title, message in taken:
            self.alerter.event(f"EVENT:{SOURCE_CONDITION_PREFIX}{key}", kind, title, message, now)
        written = getattr(self.source, "alert_events_written", None)
        if taken and written is not None:  # F6: only once the alerter has written them all
            written([key for key, *_ in taken])

    def _heartbeat(self, report: CycleReport) -> None:
        now = self.clock()
        rec = self.last_reconciliation
        session = session_state(self.store)
        payload = {
            "at": now.isoformat(),
            "mode": self.config.mode,
            "pid": os.getpid(),
            "cycle": self.cycles,
            "halted": report.halted,
            "broker_session": {"state": session["state"], "since": session.get("since"),
                               "reason": session.get("reason")},
            "halt_file": str(self.config.paths.halt_file),
            "operator_queue": {"state": "UNAVAILABLE" if self.queue_problem else "AVAILABLE",
                               "problem": self.queue_problem},
            "last_cycle": {
                "started_at": report.started_at.isoformat(),
                "skipped": report.skipped,
                "posts_processed": report.posts_processed,
                "duplicates": report.duplicates,
                "held_actions": report.held_actions,
                "faults": report.faults,
            },
            "source": {
                "name": self.source.name,
                "realtime": self.source.realtime,
                "cursor": self.source.cursor(),
                **asdict(self.health["source"]),
            },
            "broker": {
                "account": rec.account if rec else None,
                **asdict(self.health["broker"]),
            },
            "pipeline": asdict(self.health["pipeline"]),
            "reconciliation": {
                "at": rec.checked_at.isoformat() if rec else None,
                "clean": rec.clean if rec else None,
                "unexplained": [d.kind.value for d in rec.blocking] if rec else [],
                "explained": (len(rec.discrepancies) - len(rec.blocking)) if rec else 0,
            },
        }
        if self.shadow:
            payload["shadow"] = self.broker.status()
        self.store.put("health", {c: asdict(h) for c, h in self.health.items()}, now)
        self.store.put("cycles", self.cycles, now)
        self.store.put("heartbeat", payload, now)
        write_json_atomic(self.config.heartbeat_file, payload)

    # ================================================================== health

    def _failure(
        self, component: str, exc: BaseException, now: datetime, *, retry_after: float | None = None
    ) -> None:
        h = self.health[component]
        h.consecutive_failures += 1
        h.last_error = _safe_error(exc)
        h.last_error_at = now.isoformat()
        cfg = self.config.service
        # The exponent is capped (review F6): 2 ** n overflowed a float after ~1,024 failures.
        exponent = min(h.consecutive_failures - 1, MAX_BACKOFF_EXPONENT)
        backoff = min(cfg.cadence_seconds * 2**exponent, cfg.max_backoff_seconds)
        if retry_after is not None:
            backoff = min(max(backoff, retry_after), max(cfg.max_backoff_seconds, retry_after))
        h.next_attempt_at = (now + timedelta(seconds=backoff)).isoformat()
        self.store.event(
            now,
            f"{component.upper()}_FAILURE",
            error=h.last_error,
            consecutive=h.consecutive_failures,
            backoff_seconds=backoff,
        )
        # An unreadable broker needs a human at once (exposure is blocked meanwhile); the source
        # and the pipeline alert once they fail repeatedly.
        threshold = 1 if component == "broker" else cfg.failure_alert_after
        if h.consecutive_failures >= threshold:
            self.alerter.raise_(
                f"FAILURE:{component}",
                FAILURE_KIND[component],
                "Broker unreadable" if component == "broker" else f"Repeated {component} failure",
                f"{h.consecutive_failures} consecutive failures; last: {h.last_error}",
                now,
            )

    def _success(self, component: str, now: datetime) -> None:
        h = self.health[component]
        if h.consecutive_failures:
            self.store.event(now, f"{component.upper()}_RECOVERED", after=h.consecutive_failures)
        h.consecutive_failures = 0
        h.next_attempt_at = None
        h.last_success_at = now.isoformat()
        self.alerter.sweep(f"FAILURE:{component}", set(), now)


def _retry_alert(retry: dict) -> tuple[str, str, str]:
    """(kind, title, text) of the alert that says how the narrow retry while halted ended."""
    what = f"order {retry['order_id']} ({retry['order_ref']})"
    read = retry.get("as_read")
    if retry["outcome"] == "FILLED":
        return (N.PAPER_HALT_SIBLING_FILLED,
                "PAPER HALT: the named sibling FILLED: the account may be SHORT",
                (f"{what}, the sibling the HALT named, FILLED (as read: {read}). The account may "
                 "be short: check the position in TWS at once and buy any short back by hand; the "
                 "runtime buys nothing. The retry has stopped; the HALT stays"))
    return (N.PAPER_HALT_SIBLING_CANCELLED, "PAPER HALT: the named sibling is now Cancelled",
            (f"{what}, the sibling the HALT named, is gone from the open orders and Cancelled in "
             f"the completed orders (as read: {read}). The retry has stopped. The HALT stays: "
             "check the account in TWS, stop the service, then remove the HALT marker"))


def exit_report_detail(p, record: dict | None, reach: tuple[str, object], asset: str | None = None) -> str:
    """The text of EXIT_REPORTED_POSITION_STILL_HELD, true for the ledger as it is now: identifiers,
    codes and numbers only, never post text. ``record``: the recorded reports of the idea;
    ``reach``: TklInterpreter.lot_reach for it; ``asset``: the publisher's code for the idea (the
    broker symbol when unknown)."""
    reports = (record or {}).get("reports", [])
    if reports:
        source_id, revision, action_id = reports[0].rsplit(":", 2)
        rec = record or {}
        unmatched = len(rec.get("unmatched", []))
        ideas = dict(rec.get("idea", {}))                  # report -> the idea it referred to
        after = dict(rec.get("after", {}))                 # report -> the idea closed since this one
        other, shared = len(rec.get("other", [])), len(rec.get("shared", []))
        month = max(unmatched - len(ideas) - len(after) - other - shared, 0)   # a month not matched

        def named(by_report):
            ids = list(dict.fromkeys(by_report.values()))
            return f"{', '.join(ids[:3])}{', ...' if len(ids) > 3 else ''}"
        notes = []
        if ideas:
            notes.append(f"{len(ideas)} of them referred to another idea of the publisher ({named(ideas)})")
        if after:
            notes.append(f"{len(after)} of them came after the publisher stated the close of another idea on "
                         f"this asset and side, later than this one's ({named(after)})")
        if (other or month) and not _lot_month(p.contract):
            notes.append(f"{other + month} of them name a month, and the ledger records no contract month "
                         "for this lot to match it with")
        else:
            if other:
                notes.append(f"{other} of them name only contract months other than this lot's")
            if month:
                notes.append(f"{month} of them name a contract month not matched to this lot's (more than one "
                             "month, a date, a month after a word about time, or a month or number that could "
                             "not be read)")
        if shared:
            notes.append(f"{shared} of them were also recorded for another lot held then on this asset "
                         "and side")
        caveat = "".join(f"; {n}" for n in notes)
        # Only when every report is uncertain for this lot (another idea of the publisher, referred to
        # or closed since, a month not clearly the lot's, or a clause recorded for several lots) is it
        # uncertain that any of them concerns this idea; then the text says so instead of stating it.
        subject = "an exit that may concern this idea" if unmatched == len(reports) else "an exit of this idea"
        told = (f"the publisher reported {subject}, whose close it had stated, "
                f"{len(reports)} time(s) (first: source {source_id} r{revision} {action_id}){caveat}; "
                "no order was sent for any report")
    else:
        told = "the publisher reported an exit of this idea, whose close it had stated; no order was sent"
    if p.protection == "CONFIRMED" and p.stop_ref is not None:
        level = f" (level on {p.reference_key})" if p.reference_key else ""
        stop = f"confirmed stop working: {p.stop_ref} at {p.stop_price}{level}"
    else:
        stop = f"no confirmed stop (protection {p.protection or 'UNKNOWN'})"
    where = f"{asset or p.symbol} {p.position_side.value}"
    state, extra = reach
    if state == "REACHES":
        next_ = (f"a current close, reduction or stop change of the publisher on {where} acts on "
                 "this lot through the gateway's usual checks")
    elif state == "MULTIPLE":
        next_ = (f"{extra} lots of stated-closed ideas are held on {where}: the publisher's exits "
                 "and stop changes there are held (MULTIPLE_CONFIRMED_POSITIONS_OF_STATED_CLOSED_IDEAS) "
                 "until a person resolves the lots")
    elif state == "OTHER_IDEA":
        mine = f"its own open idea {extra}" if isinstance(extra, str) else f"{extra} open ideas"
        next_ = (f"the publisher's book has {mine} on {where}: its exits and stop changes refer to "
                 "that, not to this lot")
    else:
        next_ = ("the switch follow_confirmed_positions is off: the publisher's exits and stop changes "
                 "do not act on this lot")
    contract = f" {p.contract_key}" if p.contract_key else ""
    return (f"idea {p.idea_id} {p.symbol}{contract} {p.position_side.value}: {told}. The ledger "
            f"holds {p.quantity} now; {stop}. {next_[0].upper()}{next_[1:]}; otherwise decide on it at the "
            "broker by hand")


def exit_report_check_text(scope: str, idea_id: str | None, exc: BaseException,
                           waiting: dict[str, int] | None) -> str:
    """The text of one EXIT_REPORT_CHECK_FAILED alert: the error type and identifiers only. ``scope``:
    "LOT" (the check fails for the lot ``idea_id``), "WHOLE" (it fails as a whole) or "RESOLVING" (it
    fails in its shared resolution step); ``waiting``: the recorded reports per lot, None when they
    cannot be read."""
    head = (f"{N.EXIT_REPORT_CHECK_FAILED} ({type(exc).__name__}): the per-cycle check of recorded exit "
            "reports fails")
    tail = "Orders and protection are not affected"
    alert = N.EXIT_REPORTED_POSITION_STILL_HELD
    if scope == "LOT":
        n = "an unknown number of" if waiting is None else str(waiting.get(idea_id, 0))
        return (f"{head} for lot {idea_id}; {n} recorded report(s) wait for it, and its {alert} alert cannot "
                f"open, be updated or resolve until it works again. Every other lot is handled as usual. "
                f"{tail}")
    if scope == "RESOLVING":
        return (f"{head} in its shared resolution step: for a lot the ledger no longer holds, the recorded "
                f"reports are kept and its {alert} alert may stay open until it works again. Every other "
                f"lot was handled as usual. {tail}")
    n = "an unknown number of" if waiting is None else str(sum(waiting.values()))
    return (f"{head} as a whole; {n} recorded report(s) wait, and no {alert} alert can open, be updated "
            f"or resolve until it works again. {tail}")


# A number shaped like a contract month that NUMERIC_MONTH_RE leaves unread, because a "/" or a "-"
# touches it ("2026-08/2026-09", "202608/202609", "08/2026-09/2026"), because it is part of a date
# ("2026/06/30", "30/06/2026", "2026-06-31", "20260819"), or because it is a month with a two-digit
# year or a month and a day ("08/26", "6/30"). A decimal point or a thousands comma never makes one,
# so a price ("2026.50", "201550.5") is not one, and neither is a fraction in 16ths, 32nds or 64ths
# ("5/16", "3/32"). Other fractions with a two-digit denominator ("1/10") still read as one, and so
# does a six-digit number from 200000 to 209999 (the contract-term reader reads it as a year and a
# month): both only make the alert's wording conditional.
_MONTH_SHAPED_RE = re.compile(
    r"(?<![\d.,])(?:20\d{2}[-/]\d{1,2}|\d{1,2}[-/]20\d{2}"
    r"|20\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])|20\d{4})(?!\d|[.,]\d)"
    r"|(?<![\d.,/])(?:0?[1-9]|1[0-2])/(?!16|32|64)\d{2}(?![\d/]|[.,]\d)")
# A day written before a month and year makes it a date ("30 Jun 2026", "30th of June 2026"); a word
# about when something happened directly before a month makes it a time ("opened in Jun 2026", "since
# March 2026", "mid-Jun 2026"). Neither is clearly a contract month. The list is closed and generic:
# other wording about time is not recognised, and such a month is read as a contract month.
_DAY_BEFORE_RE = re.compile(r"(?<![\d.,])\d{1,2}(?:st|nd|rd|th)?\.?\s*(?:of\s+)?$", re.IGNORECASE)
_TIME_WORD_BEFORE_RE = re.compile(
    r"\b(?:in|since|on|from|until|till|through|thru|during|by|before|after|of|around|early|late|mid|"
    r"end|start|beginning|back)[\s-]*$", re.IGNORECASE)


def _lot_month(contract: str | None) -> str:
    """The contract month (YYYYMM) of a ledger lot's recorded contract, or "" when none is recorded
    or the record cannot be read."""
    try:
        expiry = (ContractRef.model_validate_json(contract).expiry or "") if contract else ""
    except ValueError:
        expiry = ""
    return expiry[:6] if len(expiry) >= 6 else ""


def _report_month(clause: str | None, contract: str | None) -> str:
    """How a report clause relates to the contract month of a lot in a month-selected family:
    "NONE" (it names no month, no date and no month-shaped number), "OWN" (only the lot's month, each
    time in a contract-month form), "OTHER" (only readable contract months other than the lot's), or
    "UNMATCHED" (anything else: several months including the lot's; a month written with a two-digit
    number that may be a day ("Jun 30"); a day before a month and year ("30 Jun 2026"); a month after a
    word about time ("opened in Jun 2026"); a full date; a month word that could not be read; a number
    shaped like a month that is not read ("2026-08/2026-09"); or a lot whose month is unknown). No
    report is kept from the lot: OTHER and UNMATCHED are recorded for it, and the alert says the
    report may concern the idea."""
    text = clause or ""
    terms = extract_terms(text)
    read = [m.span() for m in NUMERIC_MONTH_RE.finditer(text)]
    unread = [m for m in _MONTH_SHAPED_RE.finditer(text)
              if not any(a <= m.start() and m.end() <= b for a, b in read)]
    if not terms.names_a_month and not terms.expiries and not unread:
        return "NONE"
    expiry = _lot_month(contract)
    if not expiry or terms.unrecognised_months or terms.expiries or unread:
        return "UNMATCHED"
    year, month = expiry[:4], int(expiry[4:6])
    own: list[bool] = []
    for m in MONTH_YEAR_RE.finditer(text):
        if len(m.group("year")) != 4 and not re.search(r"['\u2018\u2019]", m.group(0)):
            return "UNMATCHED"                 # "Jun 30": a day or a year, not known
        before = text[:m.start()]
        if _DAY_BEFORE_RE.search(before) or _TIME_WORD_BEFORE_RE.search(before):
            return "UNMATCHED"                 # a date, or the time something happened
        y = m.group("year") if len(m.group("year")) == 4 else "20" + m.group("year")
        own.append(f"{y}{_MONTH_NAMES[m.group('mon')[:3].lower()]:02d}" == expiry)
    for m in NUMERIC_MONTH_RE.finditer(text):
        if _TIME_WORD_BEFORE_RE.search(text[:m.start()]):
            return "UNMATCHED"
        y = m.group("y1") or m.group("y2") or m.group("y3")
        mo = m.group("m1") or m.group("m2") or m.group("m3")
        own.append(f"{y}{int(mo):02d}" == expiry)
    own += [n == month for n in terms.bare_months]
    own += [n == month and year.endswith(digits) for _, _, n, digits in terms.month_codes]
    if not own:
        return "UNMATCHED"
    if not any(own):
        return "OTHER"
    return "OWN" if all(own) else "UNMATCHED"


def _single_contract_lot(contract: str | None, mapping_terms: str | None) -> bool:
    """A ledger lot's family has one contract: its recorded contract (ContractRef JSON) carries no
    contract month, strike or right, and its recorded mapping terms (if any) select no month. False when
    either record is missing or unreadable (R3 and R4 then never act on the lot)."""
    try:
        c = json.loads(contract) if contract else None
        terms = json.loads(mapping_terms) if mapping_terms else {}
    except ValueError:
        return False
    if not isinstance(c, dict) or not isinstance(terms, dict):
        return False
    if any(c.get(k) for k in ("expiry", "strike", "right")):
        return False
    return not (terms.get("contract_selection") or terms.get("contracts"))


def _check_candidate_state_dir(config: RuntimeConfig, candidate: bool) -> None:
    """Review S7: a candidate replay never writes into production's journal. With the opt-in the
    state directory must be new (no journal, execution, replay or broker store, no heartbeat) or
    marked by an earlier candidate run, and is marked; without it a marked directory is
    refused."""
    state = config.paths.state_dir
    marker = state / CANDIDATE_RUN_MARKER
    if not candidate:
        if marker.exists():
            raise ConfigError(f"the state directory {state} was used by a candidate-lexicon "
                              "replay: production never runs there; use another state_dir")
        return
    if marker.exists():
        return
    if _state_dir_used(config):
        raise ConfigError(f"a candidate-lexicon replay needs a new state directory, not {state} "
                          "(it holds a journal): experimental holds and trades never enter "
                          "production's journal; set another [paths] state_dir")
    state.mkdir(parents=True, exist_ok=True)
    marker.write_text("state directory of a candidate-lexicon replay: not production\n")


def _state_dir_used(config: RuntimeConfig) -> bool:
    """A service has run on this state directory: a heartbeat, or any service event journaled
    (every start journals SERVICE_START). Empty stores opened by the wiring do not count."""
    if config.heartbeat_file.exists():
        return True
    if not config.runtime_db.exists():
        return False
    try:
        con = sqlite3.connect(f"file:{config.runtime_db}?mode=ro", uri=True)
        try:
            return any(con.execute("SELECT 1 FROM service_events LIMIT 1").fetchall()
                       + con.execute("SELECT 1 FROM signals LIMIT 1").fetchall())
        finally:
            con.close()
    except sqlite3.Error:
        return True  # unreadable: assume it is production's


def _json(value) -> str:
    return json.dumps(value, default=str)
