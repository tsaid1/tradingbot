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
from tradingbot.runtime.config import (
    DELIVERY_EXPERIMENT_REFUSED,
    DELIVERY_FORMAT,
    DELIVERY_OPERATOR_REFUSED_TEXT,
    DELIVERY_UNDECLARED_REFUSED,
    DELIVERY_WRITE_PATH_REFUSED,
    path_inside,
)
from tradingbot.runtime.mapping import PAPER_MODE, MappingPolicy
from tradingbot.runtime.operator_lines import OperatorLineSource
from tradingbot.runtime.sources import (
    DeliveryFileSource,
    PrivateFileError,
    ReplayFileSource,
    first_line_is_delivery,
    read_private_file,
)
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
# paper-portfolio-1 (DECIDED 80; NOT authorized): the runtime's paper PORTFOLIO session, run in mode
# "paper" INSTEAD of paper-runtime-1 when the private order config names it (runtime.portfolio).
# Its own committed mapping, loaded by content, and the same bounded exit mode except that the
# protective orders are good-till-cancelled (a position is held for days, protected at the broker)
# and THE FLOOR (DECIDED 89): after an exit that ended without flattening an idea WITH a target, the
# idea's stop is placed again for what it holds (the target is not; PROTECTIVE_TARGET_NOT_REPLACED
# records it), as the core's default mode does. paper-runtime-1 keeps EXECUTION_OVERRIDES as is.
PORTFOLIO_EXPERIMENT = "paper-portfolio-1"
PORTFOLIO_MAPPING_FILE = REPO / "config" / "paper_portfolio_1.toml"
PORTFOLIO_MAPPING_SHA256 = "6d24148292b3fe770d5ea760d84767517718612440ee1f91fb120d772e7b5316"
PORTFOLIO_EXECUTION_OVERRIDES = {**EXECUTION_OVERRIDES, "protective_tif": TimeInForce.GTC,
                                 "restore_stop_beside_target": True,
                                 # PF3: the owner's attribution of a sale by hand (DECIDED 94)
                                 "attribution_in_bounded_mode": True}
# The experiments paper mode can run, each with its committed mapping's digest.
RUNTIME_EXPERIMENTS = {EXPERIMENT_NAME: MAPPING_SHA256, PORTFOLIO_EXPERIMENT: PORTFOLIO_MAPPING_SHA256}
# Environments a broker outside paper mode may never declare: an account that trades.
_TRADING_ENVIRONMENTS = (BrokerEnvironment.PAPER, BrokerEnvironment.LIVE)
_BINDING_MODULE = "tradingbot.ibkr_orders.broker"  # where every order-capable binding derives from


class PaperStartRefused(ValueError):
    """Paper mode cannot start as configured (nothing was sent)."""


def load_mapping(path: str | Path, broker=None) -> MappingPolicy:
    """The experiment's committed mapping, identified by content (refused otherwise). The
    experiment is the one the paper binding serves (``broker``; none: paper-runtime-1)."""
    experiment = EXPERIMENT_NAME if broker is None else _experiment_of(broker)
    return MappingPolicy.for_paper_experiment(path, experiment=experiment,
                                              sha256=RUNTIME_EXPERIMENTS[experiment])


def _experiment_of(broker) -> str:
    name = getattr(getattr(broker, "experiment", None), "name", None)
    if name not in RUNTIME_EXPERIMENTS:
        raise PaperStartRefused(f"paper mode runs {sorted(RUNTIME_EXPERIMENTS)} only")
    return name


def execution_overrides(broker) -> dict:
    """The coordinator's settings of the experiment the paper binding serves."""
    return (PORTFOLIO_EXECUTION_OVERRIDES if _experiment_of(broker) == PORTFOLIO_EXPERIMENT
            else EXECUTION_OVERRIDES)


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


def delivery_problem(config) -> str | None:
    """THE COLLECTOR's FILE FOR THE ONE-SHARE EXPERIMENT ONLY (the owner's DECIDED 100): why this
    paper config may not follow the S&P 500 collector's delivery file, or None. Every other source
    (``format = "posts"``): None at once, nothing read. With the delivery format, the experiment
    its private order config names (``load_order_config``: 0600, owner; read only) must be
    ``paper-runtime-1``. The runtime config never names the experiment (only the order config's
    path), so the first read of the order config is the earliest point at which it is known:
    ``runtime.app.build_service`` calls this right after it has found the ``[paper]`` table,
    before the replay file's digest, the state directory, the runtime store, the build record
    and any session. A failure to read the order config is raised as it is (``build_broker``
    would raise it). One input per session: with operator instructions it is refused before
    any read (the parse refuses it; again here for a config built around the parser)."""
    if getattr(getattr(config, "source", None), "format", None) != DELIVERY_FORMAT:
        return None
    if instructions(config) == INSTRUCTIONS_OPERATOR:
        return DELIVERY_OPERATOR_REFUSED_TEXT
    from tradingbot.ibkr_orders.config import load_order_config
    name = load_order_config(config.paper.order_config).experiment.name
    if name == EXPERIMENT_NAME:
        return None
    return (f"{DELIVERY_EXPERIMENT_REFUSED}: the S&P 500 collector's delivery file ([source] "
            f"format = \"{DELIVERY_FORMAT}\") is the source of the one-share experiment "
            f"{EXPERIMENT_NAME!r} only, one input per session; the order config names {name!r}. "
            "Nothing was built or connected")


def delivery_source_problem(broker, source) -> str | None:
    """The service's re-check of ``delivery_problem`` (a service built in code skips the
    assembly): the collector's delivery file (a ``DeliveryFileSource``) with any binding but
    paper-runtime-1's is refused, or None. Every other source: None."""
    if not isinstance(source, DeliveryFileSource):
        return None
    name = getattr(getattr(broker, "experiment", None), "name", None)
    if name == EXPERIMENT_NAME:
        return None
    return (f"{DELIVERY_EXPERIMENT_REFUSED}: the S&P 500 collector's delivery file is the source "
            f"of the one-share experiment {EXPERIMENT_NAME!r} only; this binding serves {name!r}")


def _undeclared_delivery_text(path) -> str:
    return (f"{DELIVERY_UNDECLARED_REFUSED}: name the owner's own replay file as [source] file, or, "
            f"for a session of {EXPERIMENT_NAME!r} on the S&P 500 collector's file, declare it with "
            f"[source] format = \"{DELIVERY_FORMAT}\". The source file {path} is the collector's "
            "delivery file (its first complete line is one of the collector's), which no other "
            "format reads. Nothing was built or written")


def undeclared_delivery_problem(config) -> str | None:
    """THE GUARD (the delivery reviewer's reply_5, section 3, and reply_6: DECIDED 100 made
    literal): the collector's delivery file is read only as declared. A config that declares the
    delivery format: None (``delivery_problem`` holds it to paper-runtime-1). Any other paper
    config, live or operator, either experiment: its source file's first complete line is judged
    by the delivery source's own parser (``sources.first_line_is_delivery``), and a delivery line
    is refused. ``runtime.app.build_service`` calls this right after the replay file's digest,
    which has checked that the file is the user's own (0600) and read it whole: before the state
    directory, the runtime store, the build record and any session, so nothing is written. An
    empty file, or one whose first line is not complete yet, passes (nothing is judged; what the
    collector writes to it later is acted on by no other format: the replay reader stops at a
    delivery line, the operator reader refuses it). A failure to read: ``PaperStartRefused``, as
    the digest's."""
    if getattr(getattr(config, "source", None), "format", None) == DELIVERY_FORMAT:
        return None
    path = config.source.file
    try:
        data = read_private_file(path)
    except PrivateFileError as exc:
        raise PaperStartRefused(f"the replay file {exc}") from None
    except OSError as exc:
        raise PaperStartRefused(f"the replay file {path} cannot be read: "
                                f"{type(exc).__name__}") from None
    return _undeclared_delivery_text(path) if first_line_is_delivery(data) else None


def undeclared_delivery_source_problem(source) -> str | None:
    """The service's re-check of ``undeclared_delivery_problem`` (a service built in code skips
    the assembly): a replay or operator source, not the delivery source, whose file's first
    complete line is a delivery line is refused. A source with no file (a stand-in whose type
    alone is checked), a file it cannot read here, or one that is not the user's own: None (its
    reader refuses it at every poll, as before)."""
    if isinstance(source, DeliveryFileSource) or not isinstance(source, ReplayFileSource):
        return None
    path = getattr(source, "path", None)
    if path is None:
        return None
    try:
        data = read_private_file(path)
    except (PrivateFileError, OSError):
        return None
    return _undeclared_delivery_text(path) if first_line_is_delivery(data) else None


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
    problem = delivery_source_problem(broker, source)  # the collector's file: paper-runtime-1's
    if problem:  # only (DECIDED 100), before the bindings are told apart below
        return problem
    problem = undeclared_delivery_source_problem(source)  # the collector's file read only as
    if problem:  # declared (the guard)
        return problem
    from tradingbot.ibkr_orders.caps import EXPERIMENTS
    from tradingbot.ibkr_orders.portfolio_binding import PortfolioPaperBroker
    from tradingbot.ibkr_orders.runtime_binding import IndexExitPaperBroker
    if (isinstance(broker, PortfolioPaperBroker)  # paper-portfolio-1 (DECIDED 80)
            and broker.experiment is EXPERIMENTS.get(PORTFOLIO_EXPERIMENT)
            and broker_environment(broker) is BrokerEnvironment.PAPER):
        return None
    if (not isinstance(broker, IndexExitPaperBroker) or isinstance(broker, PortfolioPaperBroker)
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
    name = getattr(getattr(cfg, "experiment", None), "name", None)  # paper-portfolio-1: its own
    name = name if name in RUNTIME_EXPERIMENTS else EXPERIMENT_NAME
    return cfg.state_dir / JOURNAL_DIR / f"{name}.evidence" / f"build-{commit}.json"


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


def session_inputs(config, *, lexicon_sha256: str | None, replay_sha256: str,
                   experiment: str = EXPERIMENT_NAME) -> dict:
    """What the session's approval names (the review's section 1): the SHA-256 of the runtime
    config as it was read and parsed (None: not read from a file), of the lexicon as parsed (None:
    no lexicon), of the replay file at start, and the committed mapping's. An operator session
    also names its kind (``instructions``); a live session on the owner's own replay file has
    exactly those five keys, as before.
    With the collector's delivery file as the source, and only then, whether the session is
    marked a rehearsal (``delivery_rehearsal``; N3, the review of d68dd24) and the notification
    channels its alerts go to (``delivery_notify_channels``; F3, the review of 6c6dcdf)."""
    inputs = {"experiment": experiment,
              "runtime_config_sha256": getattr(config, "source_sha256", None),
              "lexicon_sha256": lexicon_sha256, "replay_file_sha256": replay_sha256,
              "mapping_sha256": RUNTIME_EXPERIMENTS[experiment]}
    if instructions(config) == INSTRUCTIONS_OPERATOR:
        inputs["instructions"] = INSTRUCTIONS_OPERATOR
        inputs["evidence"] = OPERATOR_EVIDENCE
    source = getattr(config, "source", None)
    if getattr(source, "format", None) == DELIVERY_FORMAT:  # nothing added for any other source
        inputs["delivery_rehearsal"] = source.rehearsal is True
        # F3 (the review of 6c6dcdf, section 3): the channels the alerts go to, as the notifier
        # is built from the config (runtime.app.build_notifier), so the approval names them
        # from what the runtime printed
        notify = config.notify
        inputs["delivery_notify_channels"] = list(dict.fromkeys(
            [*notify.channels, *(["macos"] if notify.macos else [])]))
    return inputs


def anchor_limits(mapping: MappingPolicy) -> dict[str, float]:
    """The anchored entry's three age limits in the committed paper mapping (its one family): the
    signal's, the index value's and the execution quote's. The binding's send-time deadline of an
    opening is the earliest of each observation plus its limit."""
    anchors = [e.entry_anchor for e in mapping.entries.values()
               if getattr(e, "entry_anchor", None) is not None]
    if getattr(mapping, "paper_experiment", None) == PORTFOLIO_EXPERIMENT:
        from tradingbot.runtime.portfolio import anchor_limits as portfolio_limits
        return portfolio_limits(mapping, PaperStartRefused)
    if len(anchors) != 1 or anchors[0].max_reference_last_age_seconds is None:
        raise PaperStartRefused("the paper mapping must anchor exactly one family by the index's "
                                "last")
    a = anchors[0]
    return {"signal": float(a.max_signal_age_seconds),
            "index": float(a.max_reference_last_age_seconds),
            "quote": float(a.max_quote_age_seconds)}


def hand_limits(service) -> None:
    """At start, once (``RuntimeService.__init__``, paper mode only): the binding's limits. Every
    paper binding: the anchored entry's limits for the opening's send deadline (``anchor_limits``),
    exactly as before. paper-portfolio-1's binding only (``runtime.portfolio.hand_close_limit``):
    also the close's quote-age limit and the clock its check measures with, read from the
    execution core itself, so that the check before the stop's cancel and the close's own check
    cannot disagree about what "old" means (DECIDED 94)."""
    service.broker.anchor_limits = anchor_limits(service.mapping)
    if getattr(service.broker, "portfolio_rules", None) is not None:
        from tradingbot.runtime.portfolio import hand_close_limit
        hand_close_limit(service.broker, service.coordinator, service.store)


# DECIDED 94 (PF3): the operator CLI's actions a paper session admits, for paper-portfolio-1 only:
# create the queue once, read it, and queue the owner's attribution of a sale by hand; the paper
# service applies it. Every other action, and every action for paper-runtime-1, is refused.
PAPER_OPERATOR_COMMANDS = frozenset({"init", "list", "history", "attribute"})
PAPER_OPERATOR_REFUSED = ("tb_operator does not run in paper mode: act in TWS and see "
                          "docs/RUNTIME.md (paper mode)")


def operator_cli_problem(config, command: str) -> str | None:
    """Why ``scripts/tb_operator.py`` refuses ``command`` for this paper config, or None. Reads the
    private order config (``load_order_config``: 0600, owner) for the experiment it names; any
    failure to read it refuses."""
    try:
        from tradingbot.ibkr_orders.config import load_order_config
        name = load_order_config(config.paper.order_config).experiment.name
    except Exception:  # noqa: BLE001 - unreadable: refused, as for any paper config before
        return PAPER_OPERATOR_REFUSED
    if name != PORTFOLIO_EXPERIMENT:
        return PAPER_OPERATOR_REFUSED
    if command not in PAPER_OPERATOR_COMMANDS:
        return (f"in paper mode tb_operator admits only {', '.join(sorted(PAPER_OPERATOR_COMMANDS))} "
                f"for {PORTFOLIO_EXPERIMENT}: {command} is refused (act in TWS; docs/RUNTIME.md, "
                "paper portfolio mode)")
    return None


PAPER_QUEUE_REFUSED = "PAPER_OPERATOR_QUEUE_REFUSED"
PAPER_QUEUE_ALERT = "OPERATOR_PAPER:QUEUE_REFUSED"  # outside "PAPER:" and "OPERATOR:QUEUE" sweeps


def operator_queue_refused(service, queue) -> bool:
    """Paper mode, before the service applies its operator queue: True (nothing applied, journaled
    and alerted) unless the binding is paper-portfolio-1's and every pending request is an
    attribution (``tb_operator.py`` queues nothing else for it; paper-runtime-1 has no queue)."""
    from tradingbot.runtime import notify as N
    from tradingbot.runtime.operator_actions import ATTRIBUTE

    pending = queue.pending()
    if getattr(service.broker, "portfolio_rules", None) is not None:
        from tradingbot.runtime.portfolio import SAME_DAY, attributions_waiting
        other = sorted({r["action"] for r in pending if r["action"] != ATTRIBUTE})
        # the review's section 6: never applied while a stop of the bot still works for the
        # shares sold (the idea's stop and target as the broker lists them, above what it keeps)
        try:
            waiting = [] if other else attributions_waiting(service, pending)
        except Exception as exc:  # noqa: BLE001 - the review's round 4: a failed read waits
            waiting = [(f"the attributions wait: the broker's listing could not be read "
                        f"({type(exc).__name__}); {SAME_DAY}")]
        if not other and not waiting:
            service.alerter.sweep(PAPER_QUEUE_ALERT, set(), service.clock())
            return False
        why = ("; ".join(waiting) if waiting else
               f"{', '.join(other)} pending: only the attribution of a sale by hand applies here")
    else:
        why = f"{EXPERIMENT_NAME} has no operator tool"
    if pending:
        service.store.event(service.clock(), PAPER_QUEUE_REFUSED, detail=why,
                            pending=len(pending))
        service.alerter.raise_(PAPER_QUEUE_ALERT, N.OPERATOR_ACTION,
                               "Operator queue not applied in paper mode",
                               f"{why}; nothing in the queue was applied", service.clock())
    return True


def operator_requests_applied(service, results: list[dict]) -> None:
    """Paper mode, after the service applied its operator queue: paper-portfolio-1 records each
    applied attribution in its campaign journal (``runtime.portfolio``); else nothing."""
    if getattr(service.broker, "portfolio_rules", None) is not None:
        from tradingbot.runtime.portfolio import attributions_applied
        attributions_applied(service, results)


def lockout_reason(service, exc) -> str:
    """The service's lockout reason for a ``BrokerIdentityError`` at a (re)connect: the owner's C12
    code when paper-portfolio-1's binding reports a changed contract
    (``portfolio_binding.ContractChangedLockout``); otherwise the one it always was."""
    if getattr(service.broker, "portfolio_rules", None) is not None:
        reason = getattr(exc, "lockout_reason", None)
        if reason:
            return reason
    return "IDENTITY_CHECK_FAILED"


def _contract_changed(service, reason) -> bool:
    """paper-portfolio-1's binding locked out on a changed contract id. Any other binding, in any
    mode, returns before anything is imported (the review's round 5: these run at every lockout,
    the alert's every cycle while it lasts, and a shadow process never loads the order package)."""
    if getattr(service.broker, "portfolio_rules", None) is None:
        return False
    from tradingbot.ibkr_orders.portfolio_binding import CONTRACT_CHANGED
    return reason == CONTRACT_CHANGED


CONTRACT_CHANGED_KEY = "paper_portfolio_contract_changed"  # the C12 lockout's detail, for its alert


def lockout_record_text(service, reason: str, detail: str, now) -> str:
    """The text of the execution core's record of the lockout (``BROKER_RECONNECT_PENDING``). The
    owner's C12: the lockout's detail (the contract, its old and new ids) is kept for its alert."""
    if _contract_changed(service, reason):
        service.store.put(CONTRACT_CHANGED_KEY, {"detail": detail}, now)
        return (f"{detail}: no broker call and no retry until the session is ended "
                "(docs/RUNTIME.md, paper portfolio mode, \"When trading in a contract has ended\")")
    return f"broker identity lockout: {reason}"


def lockout_alert(service, session: dict) -> tuple[str, str, str, str] | None:
    """The owner's C12 alert (key, kind ``PORTFOLIO_CONTRACT_CHANGED``, title, text) for a lockout
    on a changed contract id, or None (every other lockout alerts as it always did). Names the
    contract and both ids, as the lockout recorded them (``lockout_record_text``). Nothing is
    imported unless the binding is paper-portfolio-1's (``_contract_changed`` first)."""
    if not _contract_changed(service, session.get("reason")):
        return None
    from tradingbot.ibkr_orders.portfolio_binding import CONTRACT_CHANGED
    detail = (service.store.get(CONTRACT_CHANGED_KEY) or {}).get("detail", CONTRACT_CHANGED)
    text = (f"{detail}. The service makes no further broker call and no retry: nothing is read, "
            "placed, amended or cancelled from now on. Inspect that contract's positions and "
            "working orders in TWS at once. tb_operator refuses clear-lockout in paper mode and a "
            "restart is refused while the broker resolves the new id: stop the service and follow "
            "docs/RUNTIME.md (paper portfolio mode, \"When trading in a contract has ended\")")
    return (f"BROKER:{CONTRACT_CHANGED}", CONTRACT_CHANGED,
            "PAPER PORTFOLIO LOCKED OUT: the contract changed", text)


def close_read_evidence(coordinator, out, now) -> None:
    """THE FIRST SESSION'S EVIDENCE of the close's own quote read (the review's C10; the lead's
    item 10), from ``service._PaperCoordinator._usable_quote`` after the core's check returned.
    Every binding but paper-portfolio-1's returns here at once, before anything. A quote that
    PASSED inside a non-opening's execution is kept in the binding's memory (journaled at the
    paper cycle's end): its age, the limit and the room. The age is MEASURED IMMEDIATELY AFTER THE
    CHECK: at the check's own ``now`` when the core was given one, else at the coordinator's clock
    read once more here, at most microseconds after the check's own read, so it is never smaller
    than the age the check judged."""
    broker = coordinator.broker
    if getattr(broker, "portfolio_rules", None) is None:
        return
    q, why = out
    if q is None or why is not None or not getattr(broker, "non_opening", False):
        return
    at = now if now is not None else coordinator.clock()
    age = (at - q.received_at).total_seconds()
    limit = float(coordinator.policy.max_quote_age_seconds)
    # the action the core is executing names its idea under ``idea_reference`` (the real action,
    # ``event_models.TradeAction``, has no ``idea_id``: the review's round 7); kept as it is (no
    # I/O here) and resolved in the core's ledger when journaled
    action = getattr(coordinator, "paper_action", None)
    broker.evidence_reports.append({
        "kind": "CLOSE_READ", "action_idea_reference": getattr(action, "idea_reference", None),
        "symbol": q.contract.symbol, "con_id": q.contract.con_id,
        "age_seconds_measured_after_the_check": age, "limit_seconds": limit,
        "room_seconds": limit - age, "received_at": q.received_at.isoformat(),
        "measured_at": at.isoformat(), "order_refs": None})


def journal_evidence(service, now) -> None:
    """At every paper cycle's end, and at its start before the HALT check (``service.
    RuntimeService._journal_paper_reports``, guarded there): paper-portfolio-1's first-session
    evidence kept in memory is journaled now (``runtime.portfolio.journal_evidence``, the only
    place it is journaled: never in the refresh, the review's round 7; each record is taken once,
    and put back if it could not be journaled). Every other binding returns at once. Still lost:
    what a crash, or a kill of the service, takes between a decision and the end of its cycle (the
    review's round 6)."""
    if getattr(service.broker, "portfolio_rules", None) is None:
        return
    from tradingbot.runtime.portfolio import journal_evidence as journal
    journal(service, now)


def evidence_problem(coordinator, exc: BaseException) -> None:
    """An exception of ``close_read_evidence``, which ``service._PaperCoordinator._usable_quote``
    swallowed so that the core never sees it (the review's round 6), or of ``journal_evidence``,
    which ``service.RuntimeService._journal_paper_reports`` swallowed so that the cycle never sees
    it (the review's round 7): counted on paper-portfolio-1's
    binding by its type (journaled at the next call of ``runtime.portfolio.journal_evidence``, no
    alert); nothing for any other binding."""
    broker = coordinator.broker
    if getattr(broker, "portfolio_rules", None) is None:
        return
    problems = dict(getattr(broker, "evidence_problems", None) or {})
    name = type(exc).__name__
    problems[name] = problems.get(name, 0) + 1
    broker.evidence_problems = problems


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


def build_broker(order_config: Path, *, state_dir: Path, session_factory=None,
                 refuse_inside: Path | None = None):
    """The assembly of paper mode (``runtime.app.build_service``): the private order config
    (``load_order_config``: 0600, owner, paper only; it must name ``paper-runtime-1`` or
    ``paper-portfolio-1``, and ``paper-runtime-1`` only with the collector's delivery file as the
    source, as ``delivery_problem`` checked before this), the BUILD
    RECORD (``build_problem``: this checkout's record in the named experiment's own evidence
    directory, ``build_record_path``; refused otherwise, before any session), the order session
    (exactly ``PaperOrderSession``;
    ``session_factory`` is a test seam whose result must still be one), connected (identity gate,
    order-mode check, contract, baseline), then the binding (the index resolved once; what it
    sends recorded in ``state_dir``). Anything that fails disconnects the session.
    ``refuse_inside`` (only with the collector's delivery file as the source, C5; None for every
    other source): its folder; an order config whose state directory lies in it is refused here,
    as soon as that config is read, before the build record and any session."""
    from tradingbot.ibkr_orders.config import load_order_config
    from tradingbot.ibkr_orders.runtime_binding import IndexExitPaperBroker

    cfg = load_order_config(order_config)
    if cfg.experiment.name not in RUNTIME_EXPERIMENTS:
        raise PaperStartRefused(f"the order config names {cfg.experiment.name!r}; paper mode runs "
                                f"{EXPERIMENT_NAME!r} or {PORTFOLIO_EXPERIMENT!r} only")
    if refuse_inside is not None and path_inside(cfg.state_dir, refuse_inside):
        raise PaperStartRefused(f"{DELIVERY_WRITE_PATH_REFUSED}: the order config's state_dir "
                                "lies in the folder of the collector's delivery file "
                                f"({refuse_inside}). The owner's sealed review reads that folder "
                                "and the runtime writes nothing there: move it outside the S&P "
                                "500 record's private root")
    from tradingbot.ibkr_orders.session import PaperOrderSession  # the broker SDK, from here on

    problem = build_problem(cfg)  # before any session: this experiment's own build record
    if problem:
        raise PaperStartRefused(f"BUILD REFUSED: {problem}")

    def connected():
        session = (session_factory or PaperOrderSession)(cfg)
        if not isinstance(session, PaperOrderSession):
            raise PaperStartRefused("paper mode runs on a PaperOrderSession only")
        try:
            session.connect()
        except BaseException:
            session.disconnect()
            raise
        return session

    session = connected()
    try:
        if cfg.experiment.name == PORTFOLIO_EXPERIMENT:  # DECIDED 80: the portfolio's binding
            from tradingbot.ibkr_orders.portfolio_binding import PortfolioPaperBroker
            return PortfolioPaperBroker(session, sent_record=Path(state_dir) / SENT_RECORD,
                                        halt_file=Path(state_dir) / PAPER_HALT_FILE,
                                        reconnect_session=connected)
        return IndexExitPaperBroker(session, sent_record=Path(state_dir) / SENT_RECORD,
                                    halt_file=Path(state_dir) / PAPER_HALT_FILE)
    except BaseException:
        session.disconnect()
        raise


def size_openings(service, post, mapped, decisions, quotes, now):
    """paper-portfolio-1 only: every opening and addition sized from the broker's own balance
    before the gateway decides (``runtime.portfolio.size_openings``). Any other binding: the
    post's actions and quotes exactly as they are."""
    if getattr(service.broker, "portfolio_rules", None) is None:
        return mapped, quotes
    from tradingbot.runtime.portfolio import size_openings as size
    return size(service, post, mapped, decisions, quotes, now)


def record_reconciliation(service, rec, now) -> None:
    """paper-portfolio-1 only: the reconciliation's result, for the round-trip count."""
    if getattr(service.broker, "portfolio_rules", None) is not None:
        from tradingbot.runtime.portfolio import record_reconciliation as record
        record(service, rec, now)


__all__ = ["BUILD_RECORD_SCRIPT", "CONTRACT_CHANGED_KEY", "EXECUTION_OVERRIDES",
           "EXIT_VALIDITY_SECONDS", "EXPERIMENT_NAME", "INSTRUCTIONS_LIVE",
           "INSTRUCTIONS_OPERATOR", "LINE_NOT_LIVE", "LINE_NOT_OPERATOR", "MAPPING_FILE",
           "MAPPING_SHA256", "OPERATOR_EVIDENCE", "OPERATOR_LINE_NOT_OWNERS",
           "OPERATOR_LINE_REFUSED", "OPERATOR_REVISION", "OPERATOR_TIMES_DIFFER",
           "PAPER_HALT_FILE", "PAPER_MODE", "PAPER_OPERATOR_COMMANDS", "PAPER_QUEUE_REFUSED",
           "PORTFOLIO_EXECUTION_OVERRIDES", "PORTFOLIO_EXPERIMENT", "PORTFOLIO_MAPPING_FILE",
           "PORTFOLIO_MAPPING_SHA256", "RUNTIME_EXPERIMENTS", "WORKING_WHILE_FLAT",
           "PaperStartRefused", "anchor_limits", "build_broker", "build_problem",
           "build_record_path", "close_read_evidence", "evidence_problem", "execution_overrides",
           "hand_limits", "instructions", "journal_evidence", "line_problem", "load_mapping",
           "lockout_alert", "lockout_reason", "lockout_record_text", "operator_cli_problem",
           "operator_identity_problem", "operator_line_problem", "operator_queue_refused",
           "operator_requests_applied", "order_capable_problem", "record_reconciliation",
           "replay_file_sha256", "service_problem", "session_inputs", "size_openings",
           "working_while_flat"]
