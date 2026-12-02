"""``mode = "paper"``: the runtime on ONE named paper experiment (DECIDED 72; NOT authorized to run).

The owner merges this and approves each paper session. The service is the same as in mock and
shadow mode (source -> interpreter -> mapping policy -> gateway -> execution core); only the
broker differs: the order-capable binding of the experiment ``paper-runtime-1``
(``IndexExitPaperBroker``) on a ``PaperOrderSession`` built from the private order config, which
can only NAME the experiment. Every placement and amendment passes the session's guard, its
re-check before the frame and the submission journal; a cancel passes only the session's own
cancel path (a READY session, its own one-shot permit; never guarded, journaled or counted). There
is no second way to the wire.

This module is the ONLY place in the runtime that names the order package, and it imports it
only inside its functions, which run in paper mode only: a mock or shadow process never loads it.

The narrow openings, each THE OWNER'S DECISION to accept:

* the mapping: the ONE committed file ``config/paper_runtime_1_sp500.toml``, loaded by content
  (``MAPPING_SHA256``): the approved S&P 500 setup with one share. A what-if file stays unloadable
  by any service; the what-if-only keys stay refused in every other mode, service and file;
* the service: ``mode = "paper"`` runs only on that binding (environment PAPER, the experiment's
  caps), only from a local replay file, never with a what-if mapping or a candidate lexicon; and
  every OTHER mode refuses that binding, any order-capable paper binding and any broker declaring
  PAPER or LIVE (``order_capable_problem``);
* the exit mode: the bounded one of the paper experiments (``EXECUTION_OVERRIDES``): protective
  orders DAY, a close as a SELL limit at the fresh bid, cancelled after ``EXIT_VALIDITY_SECONDS``
  unfilled and never resent.
"""
from __future__ import annotations

import hashlib
import sys
from datetime import UTC, datetime
from pathlib import Path

from tradingbot.execution.broker import BrokerEnvironment, TimeInForce, broker_environment
from tradingbot.runtime.mapping import PAPER_MODE, MappingPolicy
from tradingbot.runtime.operator_lines import OperatorLineSource
from tradingbot.runtime.sources import PrivateFileError, ReplayFileSource, read_private_file
from tradingbot.source_events import Provenance

EXPERIMENT_NAME = "paper-runtime-1"
# The kinds of instruction line a session may act on, one per session ([paper] instructions).
INSTRUCTIONS_LIVE, INSTRUCTIONS_OPERATOR = "live", "operator"
REPO = Path(__file__).resolve().parents[3]
MAPPING_FILE = REPO / "config" / "paper_runtime_1_sp500.toml"
# The committed paper mapping's SHA-256: changing the file needs this constant changed (review).
MAPPING_SHA256 = "aa182c3881099de84b16cfa839b579c4a18aaa43806c0ec6822cd1d1e816faf5"
# The bounded exit mode of the paper experiments (the order package's experiment module:
# exit_price_policy TOUCH, exit_validity_seconds = CLOSE_WAIT_SECONDS, DAY protection). Written out
# here because that module needs the broker SDK; a test asserts the two agree.
EXIT_VALIDITY_SECONDS = 10.0
EXECUTION_OVERRIDES = {"protective_tif": TimeInForce.DAY, "exit_price_policy": "TOUCH",
                       "exit_validity_seconds": EXIT_VALIDITY_SECONDS}
# Environments a broker outside paper mode may never declare: an account that trades.
_TRADING_ENVIRONMENTS = (BrokerEnvironment.PAPER, BrokerEnvironment.LIVE)
_BINDING_MODULE = "tradingbot.ibkr_orders.broker"  # where every order-capable binding derives from


class PaperStartRefused(ValueError):
    """Paper mode cannot start as configured (nothing was sent)."""


def load_mapping(path: str | Path) -> MappingPolicy:
    """The experiment's committed mapping, identified by content (refused otherwise)."""
    return MappingPolicy.for_paper_experiment(path, experiment=EXPERIMENT_NAME,
                                              sha256=MAPPING_SHA256)


def order_capable_problem(mode: str, broker) -> str | None:
    """Every mode but paper: never an order-capable paper binding, never a broker that declares
    PAPER or LIVE (so mock mode with a what-if allowance can never reach a paper session). Reads
    the order package only if the process has already loaded it (a binding cannot exist
    otherwise): a mock or shadow process never loads it here."""
    if mode == PAPER_MODE:
        return None
    env = broker_environment(broker)
    if env in _TRADING_ENVIRONMENTS:
        return f"mode {mode!r} never runs on a broker that declares {env.value}"
    binding = sys.modules.get(_BINDING_MODULE)
    if binding is not None and isinstance(broker, binding.IbkrPaperBroker):
        return f"mode {mode!r} never runs on an order-capable paper binding"
    return None


def service_problem(*, broker, source, allow_what_if_mapping: bool,
                    allow_candidate_lexicon: bool,
                    instructions: str = INSTRUCTIONS_LIVE) -> str | None:
    """Why the runtime service may not run in paper mode with these, or None. ``instructions``:
    the session's kind; an operator session reads through the chain reader only, and a live
    session never does."""
    if allow_what_if_mapping:
        return "a what-if mapping never runs in paper mode"
    if allow_candidate_lexicon:
        return "a candidate lexicon never runs in paper mode"
    if not isinstance(source, ReplayFileSource):
        return "paper mode reads its instructions from a local replay file only"
    if instructions not in (INSTRUCTIONS_LIVE, INSTRUCTIONS_OPERATOR):  # a config built in code
        return f"paper mode knows no instruction kind {instructions!r} (\"live\" or \"operator\")"
    if (instructions == INSTRUCTIONS_OPERATOR) != isinstance(source, OperatorLineSource):
        return ("an operator session reads its replay file through the operator line reader, and "
                "only an operator session does (runtime.operator_lines)")
    from tradingbot.ibkr_orders.caps import EXPERIMENTS
    from tradingbot.ibkr_orders.runtime_binding import IndexExitPaperBroker
    if (not isinstance(broker, IndexExitPaperBroker)
            or broker.experiment is not EXPERIMENTS.get(EXPERIMENT_NAME)
            or broker_environment(broker) is not BrokerEnvironment.PAPER):
        return f"paper mode runs on the {EXPERIMENT_NAME} paper binding only"
    return None


# THE BUILD RECORD (the owner's rule for order-capable runs; the review's section 8): the adapter's
# helper, whose ``check`` the experiment script runs before an order-capable stage. Paper mode runs
# it in ``build_broker``, before any order session is built, for paper-runtime-1's OWN record.
BUILD_RECORD_SCRIPT = REPO / "scripts" / "ibkr_paper_build_record.py"
_BUILD: list = []  # the helper, loaded once by path


def _build_record():
    if not _BUILD:
        import importlib.util
        spec = importlib.util.spec_from_file_location("ibkr_paper_build_record",
                                                      BUILD_RECORD_SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _BUILD.append(mod)
    return _BUILD[0]


def build_record_path(cfg, commit: str) -> Path:
    """Where paper-runtime-1's record of ``commit`` lives: its OWN evidence directory under the
    order config's state directory (a record of paper-test-3 lives in that experiment's and never
    serves here)."""
    from tradingbot.ibkr_orders.counter import JOURNAL_DIR
    return cfg.state_dir / JOURNAL_DIR / f"{EXPERIMENT_NAME}.evidence" / f"build-{commit}.json"


def build_problem(cfg) -> str | None:
    """Why this build may not run paper mode now, or None: the record of THIS checkout's commit
    in paper-runtime-1's evidence directory, checked by the adapter's ``check_record`` against
    this checkout (clean, ignored files under ``src`` and ``scripts`` included) and THIS process
    (its Python, the broker SDK and the ``tradingbot`` it imported), with the one date rule.
    Reads git and one file; no socket."""
    helper = _build_record()
    try:
        commit = helper.current_build(helper.REPO)["commit"]
        record = helper.read_record(build_record_path(cfg, commit))
    except helper.BuildRefused as exc:
        return f"{exc} (record this build first: docs/RUNTIME.md, paper mode)"
    problems = helper.check_record(record, helper.REPO, datetime.now(UTC),
                                   helper.runtime_facts())
    return "; ".join(problems) or None


# What the binding sent, kept across restarts (the runtime's own state directory; no account).
SENT_RECORD = "paper_sent_orders.json"
# The HALT marker (correction round 1, the review's section 4): written by the binding when an
# index exit sold the share and its sibling could not be confirmed cancelled (or both sold). While
# it exists no cycle acts and nothing is sent; only the owner removes it, the service stopped.
PAPER_HALT_FILE = "PAPER_HALT"
# The reconciliation rule: a working order of the experiment while the ledger or the broker holds
# no share is an open exception of this kind (the execution store), and no opening is sent while
# one is open. The text names the order and, for a sale, says to cancel it in TWS at once.
WORKING_WHILE_FLAT = "PAPER_WORKING_ORDER_WHILE_FLAT"
WATCH_SECONDS = 0.05  # between cycles the runtime looks at the exits this often (in memory)


def replay_file_sha256(path: str | Path) -> str:
    """THE REPLAY FILE (the review's section 1): in paper mode the instruction source, so held to
    the order config's own rule: the user's own regular file, no symlink, not readable by others
    (0600); refused otherwise (``PaperStartRefused``). Returns the SHA-256 of the bytes read
    through the checked descriptor (the file as it is now)."""
    try:
        return hashlib.sha256(read_private_file(path)).hexdigest()
    except PrivateFileError as exc:
        raise PaperStartRefused(f"the replay file {exc}") from None
    except OSError as exc:
        raise PaperStartRefused(f"the replay file {path} cannot be read: "
                                f"{type(exc).__name__}") from None


# THE PROVENANCE LOCK (the owner's decision of 2 December 2026, DECIDED 82; the review of e797369,
# section 5): every line of the replay file is the owner's instruction, written live. A line with
# any other provenance than LIVE_API_USER_CONTEXT would be decided as history (as of its own
# publication, every quote read stamped no later than that), outside the signal-age rule: paper
# mode refuses it, before anything acts on it, with this reason, journaled and alerted.
LINE_NOT_LIVE = "PAPER_REPLAY_LINE_NOT_LIVE"
# ONE KIND PER SESSION (the owner's DECIDED 91): ``[paper] instructions`` names the one kind of line
# the session acts on. "live" (the default: the lock above, unchanged) or "operator": then only an
# OPERATOR_AUTHORED line written by the one writer is acted on, and a live line is refused with
# ``LINE_NOT_OPERATOR``; every other provenance is refused in both. A refusal in an operator
# session is journaled and alerted as ``OPERATOR_LINE_REFUSED`` (its reason names the rule).
LINE_NOT_OPERATOR = "PAPER_REPLAY_LINE_NOT_OPERATOR"
OPERATOR_LINE_REFUSED = "PAPER_OPERATOR_LINE_REFUSED"
# KEPT APART (DECIDED 89: "Record the results as evidence about execution"): what an operator
# session's start record and every evidence export of it say.
OPERATOR_EVIDENCE = "operator-authored: execution evidence, not publisher evidence"


def instructions(config) -> str:
    """The kind of instruction line a paper config declares ("live" when it says nothing)."""
    paper = getattr(config, "paper", None)
    return getattr(paper, "instructions", INSTRUCTIONS_LIVE) if paper is not None \
        else INSTRUCTIONS_LIVE


def line_problem(post, instructions: str = INSTRUCTIONS_LIVE, chain: str | None = None,
                 ) -> str | None:
    """Why paper mode refuses this replay line before acting on it, or None: the lock admits
    exactly the session's kind (``RuntimeService._handle``).

    * "live" (unchanged): only a line whose provenance is ``LIVE_API_USER_CONTEXT``
      (``LINE_NOT_LIVE`` and the line's provenance otherwise);
    * "operator": only an ``OPERATOR_AUTHORED`` line (``LINE_NOT_OPERATOR`` otherwise) that is
      itself as the writer writes it (``operator_line_problem``) and whose place in the file's
      chain holds (``chain``: the reader's verdict, ``runtime.operator_lines``)."""
    if instructions == INSTRUCTIONS_LIVE:
        if post.provenance == Provenance.LIVE_API_USER_CONTEXT:
            return None
        return f"{LINE_NOT_LIVE}: provenance {getattr(post.provenance, 'value', post.provenance)}"
    if instructions != INSTRUCTIONS_OPERATOR:  # never configured (parse refuses it): fail closed
        return f"{LINE_NOT_OPERATOR}: the session declares no known kind ({instructions!r})"
    if post.provenance != Provenance.OPERATOR_AUTHORED:
        return (f"{LINE_NOT_OPERATOR}: provenance "
                f"{getattr(post.provenance, 'value', post.provenance)}"
                + (f"; {chain}" if chain else ""))
    return chain or operator_line_problem(post)


# OPERATOR-AUTHORED LINES (the owner's DECIDED 89 and 91): an instruction the owner wrote himself
# is identified truthfully. What it says about its AUTHOR: the owner (``OPERATOR_AUTHOR_ID``),
# never the publisher's identity or a verified publisher post. ``verified_author`` must be true
# because the gateway acts on no line without it (``gate_source``: SOURCE_NOT_AUTHENTICATED). On an
# operator line it is ASSERTED by the line itself (the writer writes it true) and protected only by
# the file's permissions (0600, the owner's user); nothing outside the line verifies it, and this
# lock checks only that the line asserts it together with the author ``OPERATOR_AUTHOR_ID``.
OPERATOR_LINE_NOT_OWNERS = "PAPER_OPERATOR_LINE_NOT_THE_OWNERS"


def operator_identity_problem(post) -> str | None:
    """Why an OPERATOR_AUTHORED line does not identify its author truthfully, or None: its author
    must be ``OPERATOR_AUTHOR_ID`` (never a publisher's id), ``verified_author`` asserted (see
    above: by the line itself), its text complete and not a repost (what the one writer always
    writes)."""
    from tradingbot.source_events import OPERATOR_AUTHOR_ID
    if post.author_id != OPERATOR_AUTHOR_ID:
        return (f"{OPERATOR_LINE_NOT_OWNERS}: author {post.author_id!r}, not {OPERATOR_AUTHOR_ID!r} "
                "(an operator line never claims another author)")
    if not post.verified_author or not post.text_complete or post.is_repost:
        return (f"{OPERATOR_LINE_NOT_OWNERS}: not as the writer writes it (verified_author "
                f"{post.verified_author}, text_complete {post.text_complete}, is_repost "
                f"{post.is_repost})")
    return None


# THE TIMESTAMP IS THE WRITING (DECIDED 91): the one writer stamps both times of a line at the
# moment it writes it, and an instruction is never revised (write a new line instead).
OPERATOR_TIMES_DIFFER = "PAPER_OPERATOR_LINE_TIMES_DIFFER"
OPERATOR_REVISION = "PAPER_OPERATOR_LINE_REVISION"


def operator_line_problem(post) -> str | None:
    """Why paper mode refuses this OPERATOR_AUTHORED line for what the line itself says, or None:
    its author (``operator_identity_problem``), a revision other than 1, or a ``published_at``
    that is not its ``received_at`` (both are the moment the writer wrote it). The chain (the
    file's order and integrity) is the reader's (``runtime.operator_lines``)."""
    problem = operator_identity_problem(post)
    if problem:
        return problem
    if post.revision != 1 or post.revised_at is not None:
        return f"{OPERATOR_REVISION}: revision {post.revision} (an instruction is written once)"
    if post.published_at != post.received_at:
        return (f"{OPERATOR_TIMES_DIFFER}: published_at {post.published_at.isoformat()} is not "
                f"received_at {post.received_at.isoformat()} (the writer stamps both at once)")
    return None


def session_inputs(config, *, lexicon_sha256: str | None, replay_sha256: str) -> dict:
    """What the session's approval names (the review's section 1): the SHA-256 of the runtime
    config as it was read and parsed (None: not read from a file), of the lexicon as parsed (None:
    no lexicon), of the replay file at start, and the committed mapping's. An operator session
    also names its kind (``instructions``); a live session's inputs are exactly as before."""
    inputs = {"experiment": EXPERIMENT_NAME,
              "runtime_config_sha256": getattr(config, "source_sha256", None),
              "lexicon_sha256": lexicon_sha256, "replay_file_sha256": replay_sha256,
              "mapping_sha256": MAPPING_SHA256}
    if instructions(config) == INSTRUCTIONS_OPERATOR:
        inputs["instructions"] = INSTRUCTIONS_OPERATOR
        inputs["evidence"] = OPERATOR_EVIDENCE
    return inputs


def anchor_limits(mapping: MappingPolicy) -> dict[str, float]:
    """The anchored entry's three age limits in the committed paper mapping (its one family): the
    signal's, the index value's and the execution quote's. The binding's send-time deadline of an
    opening is the earliest of each observation plus its limit."""
    anchors = [e.entry_anchor for e in mapping.entries.values()
               if getattr(e, "entry_anchor", None) is not None]
    if len(anchors) != 1 or anchors[0].max_reference_last_age_seconds is None:
        raise PaperStartRefused("the paper mapping must anchor exactly one family by the index's "
                                "last")
    a = anchors[0]
    return {"signal": float(a.max_signal_age_seconds),
            "index": float(a.max_reference_last_age_seconds),
            "quote": float(a.max_quote_age_seconds)}


def working_while_flat(coordinator, broker) -> list[tuple[str, str]]:
    """THE RECONCILIATION RULE of paper mode: (order reference, text) of every working order of the
    experiment while the ledger or the broker's position holds no share. Not counted: the
    execution core's own entry while it works unfilled (or of unknown outcome) and that entry's
    exits, held by the broker until it fills (they cannot fire before). READS the broker (its
    open orders and positions); raises ``BrokerError`` when a read fails (nothing concluded).
    The text distinguishes the cases. The broker holds no share (whatever the ledger says): a
    working sale would open a short, so it says to cancel it in TWS at once. The broker HOLDS the
    share and the ledger does not: a working sale is that share's protection, so it says DO NOT
    CANCEL and that the ledger disagrees with the broker. Either way the product itself cancels
    nothing here (only a sold exit's sibling, ``IndexExitPaperBroker.secure_siblings``)."""
    from tradingbot.execution.broker import OrderSide
    from tradingbot.execution.store import UNRESOLVED_STATES, IntentState
    from tradingbot.models import Action

    rows = broker.experiment_orders()
    pinned = broker.experiment_contract_id()
    held_broker = sum(p.quantity for p in broker.positions() if p.contract.con_id == pinned)
    held_ledger = sum(p.quantity for p in coordinator.ledger() if p.quantity > 0)
    if held_broker > 0 and held_ledger > 0:
        return []
    ex = coordinator.store
    entries = {i.order_ref for i in ex.intents(UNRESOLVED_STATES | {IntentState.WORKING})
               if i.action in (Action.OPEN, Action.ADD) and ex.filled_quantity(i.order_ref) == 0}
    who = "the broker" if held_broker <= 0 else "the ledger"
    out = []
    for s in rows:
        if s.order_ref in entries or (s.parent_ref is not None and s.parent_ref in entries):
            continue
        what = f"order {s.order_id} ({s.order_ref}: {s.action} {s.total_quantity} {s.order_type})"
        if s.action == OrderSide.SELL.value and held_broker > 0:
            # the broker HOLDS the share and the ledger does not: this sale is that share's
            # protection at the broker. Cancelling it would strip a held share (the review of
            # 9b41e1f, before any session item 1): never advised, and the product cancels nothing
            text = (f"DO NOT CANCEL {what}: the broker holds {held_broker} share(s) and the ledger "
                    "none: it protects that share. The ledger disagrees with the broker: check "
                    "this experiment's executions in TWS. No opening meanwhile; the product "
                    "cancels nothing")
        elif s.action == OrderSide.SELL.value:
            text = (f"{what} works while {who} holds no share: if it fires it sells a share that "
                    f"is not held (a short). CANCEL ORDER {s.order_id} IN THE TWS WINDOW AT ONCE")
        else:
            text = (f"{what} works while {who} holds no share and it is not the entry the "
                    f"execution core is working: CANCEL ORDER {s.order_id} IN THE TWS WINDOW")
        out.append((s.order_ref or f"order:{s.order_id}", text))
    return out


def build_broker(order_config: Path, *, state_dir: Path, session_factory=None):
    """The assembly of paper mode (``runtime.app.build_service``): the private order config
    (``load_order_config``: 0600, owner, paper only; it must name ``paper-runtime-1``), the BUILD
    RECORD (``build_problem``: this checkout's record in paper-runtime-1's own evidence directory;
    refused otherwise, before any session), the order session (exactly ``PaperOrderSession``;
    ``session_factory`` is a test seam whose result must still be one), connected (identity gate,
    order-mode check, contract, baseline), then the binding (the index resolved once; what it
    sends recorded in ``state_dir``). Anything that fails disconnects the session."""
    from tradingbot.ibkr_orders.config import load_order_config
    from tradingbot.ibkr_orders.runtime_binding import IndexExitPaperBroker

    cfg = load_order_config(order_config)
    if cfg.experiment.name != EXPERIMENT_NAME:
        raise PaperStartRefused(f"the order config names {cfg.experiment.name!r}; paper mode runs "
                                f"{EXPERIMENT_NAME!r} only")
    from tradingbot.ibkr_orders.session import PaperOrderSession  # the broker SDK, from here on

    problem = build_problem(cfg)  # before any session: this experiment's own build record
    if problem:
        raise PaperStartRefused(f"BUILD REFUSED: {problem}")
    session = (session_factory or PaperOrderSession)(cfg)
    if not isinstance(session, PaperOrderSession):
        raise PaperStartRefused("paper mode runs on a PaperOrderSession only")
    try:
        session.connect()
        return IndexExitPaperBroker(session, sent_record=Path(state_dir) / SENT_RECORD,
                                    halt_file=Path(state_dir) / PAPER_HALT_FILE)
    except BaseException:
        session.disconnect()
        raise


__all__ = ["BUILD_RECORD_SCRIPT", "EXECUTION_OVERRIDES", "EXIT_VALIDITY_SECONDS", "EXPERIMENT_NAME",
           "INSTRUCTIONS_LIVE", "INSTRUCTIONS_OPERATOR", "LINE_NOT_LIVE", "LINE_NOT_OPERATOR",
           "MAPPING_FILE", "MAPPING_SHA256", "OPERATOR_EVIDENCE", "OPERATOR_LINE_NOT_OWNERS",
           "OPERATOR_LINE_REFUSED",
           "OPERATOR_REVISION", "OPERATOR_TIMES_DIFFER", "PAPER_HALT_FILE", "PAPER_MODE",
           "WORKING_WHILE_FLAT", "PaperStartRefused", "anchor_limits", "build_broker",
           "build_problem", "build_record_path", "instructions", "line_problem", "load_mapping",
           "operator_identity_problem", "operator_line_problem", "order_capable_problem",
           "replay_file_sha256", "service_problem", "session_inputs", "working_while_flat"]
