"""Runtime configuration: one TOML file, validated strictly, failing closed.

Two modes run with the simulated broker for every order, fill, position and the account:
``mode = "mock"`` (a static invented market) and ``mode = "shadow"`` (real quotes from the
read-only IBKR adapter, simulated fills; ``[shadow]`` names the private paper config); a third,
``mode = "paper"``, is described below. Every table and key is checked: an unknown key, a missing
required value or a wrong type refuses to start. Every size, cap, collar, freshness and timing
value the service uses, and the expected broker account, must be written out explicitly
(``REQUIRED_KEYS``): nothing that sizes or bounds an order runs on a default (review F4). Paper
mode is the deliberate exception, the owner's to accept: it takes no ``[risk]`` table (the risk
gates run their fixed cash baseline), its exit mode is the paper experiments' bounded one (code
constants, ``runtime.paper.EXECUTION_OVERRIDES``), and every order it sends is bounded by the
experiment's caps (code constants). Relative paths resolve against the directory of the config
file. Credentials are never stored here, only the *paths* of the private files that hold them.

A third mode, ``mode = "paper"`` (runtime-to-paper, DECIDED 72; NOT authorized to run, the owner
approves each session), runs the same service on ONE named paper experiment's order-capable
binding (``paper-runtime-1``, ``tradingbot.runtime.paper``): ``[paper] order_config`` names the
private order config (which can only name the experiment), the source is a local replay file
read without compression (``PAPER_COMPRESSION_REFUSED``), and there is no invented market and no
simulated account. ``[paper] instructions`` names the one kind of instruction line the session
acts on: "live" (the default) or "operator" (the owner's own lines, ``runtime.operator_lines``).
"""

from __future__ import annotations

import hashlib
import os
import tomllib
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, PrivateAttr, ValidationError, model_validator

from tradingbot.models import MockPolicy, StrictModel
from tradingbot.risk.policy import RiskConfigError, RiskPolicy

DEFAULT_CONFIG_PATH = Path("~/.config/tradingbot/runtime.toml")
ACCEPTED_MODES = ("mock", "shadow", "paper")
DELIVERY_FORMAT = "sp500_delivery"  # the collector's delivery file as the source (paper mode only)
# Paper mode reads every replay line at its own time: a compressed replay would rebase every line
# onto the service clock from the first one read, so a line written while the service was not
# reading would look just written and pass the signal-age rule (the lead's addition to correction
# round 3, finding F1; the owner's to accept). Refused with this code before anything is built.
PAPER_COMPRESSION_REFUSED = "PAPER_SOURCE_COMPRESSION_REFUSED"
# The kinds of instruction line a paper session may declare (``[paper] instructions``), one per
# session; any other value is refused with this code before anything is built.
PAPER_INSTRUCTION_KINDS = ("live", "operator")
PAPER_INSTRUCTIONS_REFUSED = "PAPER_INSTRUCTIONS_REFUSED"
# Kept apart (DECIDED 89): the owner's vocabulary review log reads held lines as the publisher's
# vocabulary; an operator session (lines the owner wrote) never writes one.
PAPER_OPERATOR_REVIEW_LOG_REFUSED = "PAPER_OPERATOR_REVIEW_LOG_REFUSED"
OPERATOR_REVIEW_LOG_REFUSED_TEXT = (
    f"{PAPER_OPERATOR_REVIEW_LOG_REFUSED}: a paper session of operator-authored lines ([paper] "
    "instructions = \"operator\") takes no [interpreter] review_log_path: its lines are the "
    "owner's, never evidence of the publisher's vocabulary")
# The collector's delivery file as the source (C5; the review of 1a02580, F6): no path the runtime
# writes, nor its halt switch, may lie in the delivery file's folder (the collector's private
# folder, which the owner's sealed review reads). Refused with this code before anything is built.
DELIVERY_WRITE_PATH_REFUSED = "DELIVERY_WRITE_PATH_INSIDE_COLLECTOR_FOLDER"
# The collector's delivery file is the one-share experiment's source only (the owner's words,
# DECIDED 100: "available only to the one-share paper-runtime-1 experiment, one input per
# session"): a paper config whose order config names any other experiment is refused with this
# code before anything is built or connected (``runtime.paper.delivery_problem``).
DELIVERY_EXPERIMENT_REFUSED = "DELIVERY_FILE_ONE_SHARE_EXPERIMENT_ONLY"
# One input per session (DECIDED 100): the collector's delivery file is never read together with
# operator-authored lines. Refused with this code when the config is parsed, before any connection.
DELIVERY_OPERATOR_REFUSED = "DELIVERY_FILE_NOT_WITH_OPERATOR_LINES"
DELIVERY_OPERATOR_REFUSED_TEXT = (
    f"{DELIVERY_OPERATOR_REFUSED}: a session reads one input: the S&P 500 collector's delivery "
    f"file ([source] format = \"{DELIVERY_FORMAT}\") or the owner's own operator lines ([paper] "
    "instructions = \"operator\"), never both; refusing to start")
# THE GUARD (the delivery reviewer's reply_5, section 3: DECIDED 100 made literal): a paper
# config whose source file's first complete line is one of the collector's delivery lines, judged
# by the delivery source's own parser, is refused at start unless it declares the delivery format
# (which then holds it to paper-runtime-1). Refused with this code before anything is written.
DELIVERY_UNDECLARED_REFUSED = "DELIVERY_FILE_NOT_DECLARED"


class ConfigError(ValueError):
    """The configuration is missing, malformed, or asks for something this build refuses."""


def path_inside(path: str | os.PathLike, folder: str | os.PathLike) -> bool:
    """True when ``path`` is ``folder`` or lies under it, whether or not it exists yet: by its
    resolved path (symlinks, ``..``), and by the identity (device and inode) of each of its
    existing ancestors, so another spelling of the folder (a case-insensitive volume, a hard or
    symbolic link) is the folder too."""
    real, base = os.path.realpath(path), os.path.realpath(folder)
    if real == base or real.startswith(base.rstrip(os.sep) + os.sep):
        return True
    try:
        target = os.stat(folder)
    except OSError:
        return False
    p = Path(os.path.abspath(path))
    for ancestor in (p, *p.parents):
        try:
            st = os.stat(ancestor)
        except OSError:
            continue
        if (st.st_dev, st.st_ino) == (target.st_dev, target.st_ino):
            return True
    return False


def delivery_write_path_problem(config: RuntimeConfig, extra: dict | None = None) -> str | None:
    """Why this paper config may not follow the collector's delivery file, or None: the config
    keys whose path lies in the delivery file's folder (``path_inside``). ``extra``: further
    named paths (the order config's state directory, read where that config is loaded)."""
    if not (isinstance(config.source, ReplaySourceConfig)
            and config.source.format == DELIVERY_FORMAT):
        return None
    folder = config.source.file.parent
    named = {"paths.state_dir": config.paths.state_dir, "paths.halt_file": config.paths.halt_file,
             "notify.log_file": config.notification_log,
             "notify.alerts_file": config.alerts_file,
             "interpreter.review_log_path": config.interpreter.review_log_path, **(extra or {})}
    inside = [key for key, p in named.items() if p is not None and path_inside(p, folder)]
    if not inside:
        return None
    return (f"{DELIVERY_WRITE_PATH_REFUSED}: {', '.join(inside)} lie(s) in the folder of the "
            f"collector's delivery file ({folder}). The owner's sealed review reads that folder "
            "and the runtime writes nothing there: move each outside the S&P 500 record's private "
            "root")


class PathsConfig(StrictModel):
    # Holds runtime.sqlite3, execution.sqlite3, replay.sqlite3, sim_broker.sqlite3, heartbeat.json.
    state_dir: Path
    # Emergency halt: no new order or amendment; working entries are cancelled, protection sized.
    halt_file: Path
    # The source-series-to-broker-contract mapping policy (config/instrument_mapping.toml).
    mapping_file: Path


class ReplaySourceConfig(StrictModel):
    kind: Literal["replay"]
    file: Path
    # None: deliver every post with its recorded timestamps (historical replay; decisions are taken
    # at available_at + lag_seconds). A factor k: release posts in compressed real time (k times
    # faster) with timestamps rebased onto the service clock, so they behave like live posts.
    compression: float | None = Field(default=None, gt=0)
    lag_seconds: float = Field(default=5.0, ge=0)
    # Needed only when the file holds G0 archive records rather than SourcePost objects.
    expected_author_id: str | None = None
    # "posts": SourcePost objects or G0 archive records. "sp500_delivery" (DECIDED 76; paper mode
    # only, DECIDED 78): the S&P 500 collector's delivery file, followed live
    # (runtime.sources.DeliveryFileSource; always read as a private file; no compression).
    format: Literal["posts", "sp500_delivery"] = "posts"
    # The delivery format only (N3, the review of d68dd24): true marks the session a REHEARSAL,
    # which may act on the posts of a collector started in test mode (invented posts). False, the
    # default: the delivery source stops at the first post of a test-mode run. The key is refused
    # for every other format (whatever its value); the session inputs and the start message say
    # whether it is set.
    rehearsal: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def _delivery_is_live(self):
        if self.format == DELIVERY_FORMAT and self.compression is not None:
            raise ValueError("the sp500_delivery file is followed live: no compression")
        if "rehearsal" in self.model_fields_set and self.format != DELIVERY_FORMAT:
            raise ValueError(f"rehearsal is a key of the {DELIVERY_FORMAT} format only")
        return self


class XTimelineSourceConfig(StrictModel):
    kind: Literal["x_timeline"]
    # The publisher's numeric X user id. Posts by anyone else are marked unverified (gate: BLOCK).
    author_id: str = Field(pattern=r"^\d{1,20}$")
    # Private files outside the repository and cloud storage (mode 0600, directory 0700).
    token_file: Path
    client_file: Path
    max_results: int = Field(default=100, ge=5, le=100)
    max_pages: int = Field(default=10, ge=1, le=32)


SourceConfig = Annotated[ReplaySourceConfig | XTimelineSourceConfig, Field(discriminator="kind")]


class ServiceConfig(StrictModel):
    cadence_seconds: float = Field(default=5.0, gt=0, le=3600)
    max_backoff_seconds: float = Field(default=300.0, gt=0, le=86400)
    # Consecutive failures of the source or the broker before a notification is sent.
    failure_alert_after: int = Field(default=3, ge=1, le=100)
    # Reconciliation reports an intent of unknown outcome older than this as stuck.
    stuck_after_seconds: int = Field(default=60, gt=0)
    # Alerting only (never sizes or bounds an order), so optional. SOURCE_STALLED is raised when
    # the source cursor has not advanced for this long inside the activity window (unset: off).
    source_stall_after_seconds: float | None = Field(default=None, gt=0)
    # "HH:MM-HH:MM" in UTC, Monday to Friday, when the publisher is expected to post; unset:
    # always expected. Only used with source_stall_after_seconds.
    activity_window_utc: str | None = Field(default=None, pattern=r"^\d{2}:\d{2}-\d{2}:\d{2}$")
    # The watchdog reports the heartbeat stale after this long (unset: max(120, 10 x cadence)).
    heartbeat_stale_after_seconds: float | None = Field(default=None, gt=0)
    # Review N2. True (strict): an identity lockout is cleared only through a full reconnect of
    # the session (the adapter's reconnect, or a session this process opened after the lockout
    # began); an adapter that cannot reconnect stays locked out until the service is restarted.
    # False also accepts an identity read alone, journaled IDENTITY_REREAD_ONLY.
    lockout_clear_requires_full_reconnect: bool = True


class InterpreterConfig(StrictModel):
    # Optional private lexicon extension (tkl_interpreter.LexiconExtension JSON). Never committed.
    lexicon_path: Path | None = None
    # Optional PRIVATE review log for the owner's vocabulary review page (default off): one JSON
    # line per entry-rule hold caused by vocabulary, with the words and sentences involved. Must
    # lie outside the repository and every git work tree; created with mode 0600.
    review_log_path: Path | None = None
    # Default off (owner's item: position tracking). When true, the interpreter reads the bot's
    # confirmed positions (the execution ledger, read-only) beside the publisher's book as read: a
    # later exit or stop change on an asset where the publisher's book has no open idea refers to the
    # one idea whose close the publisher stated while the bot still holds its shares, and the gateway
    # then decides it with all its usual checks (docs/RUNTIME.md, "Confirmed positions"). It changes
    # what executes unattended; only the owner turns it on.
    follow_confirmed_positions: bool = False
    # CANDIDATE, default off (owner's open item on the interpreter fix, narrow option): when true, an
    # OPENING or ADDITION (a reading whose underlying action is OPEN or ADD) whose sentence looks like
    # it may not be the publisher's own (a negation or an instead-form at the verb, a third-party or
    # market subject, a non-position object, a question) keeps its reading and is HELD by the gateway
    # (SOURCE_AMBIGUITIES, POSSIBLY_NOT_OWN_ACTION) instead of trading. Exits, reductions and stop
    # changes are never held by it. It changes what executes unattended; only the owner turns it on.
    hold_possibly_not_own_entries: bool = False


class NotifyConfig(StrictModel):
    log_file: Path | None = None  # default: <state_dir>/notifications.log
    alerts_file: Path | None = None  # default: <state_dir>/alerts.jsonl (the dashboard reads it)
    # Registered channel names (runtime.notify); "macos = true" adds "macos" for compatibility.
    channels: list[str] = Field(default_factory=lambda: ["log", "alerts_file"])
    macos: bool = False
    # An alert still open is notified again this often (one condition never alerts every cycle).
    realert_seconds: float = Field(default=3600.0, ge=60)


class ExecutionSettings(StrictModel):
    """All required (see ``REQUIRED_KEYS``); the ranges are those of ``ExecutionConfig``."""

    # The coordinator refuses to trade against any other broker account.
    expected_account: str = Field(min_length=1)
    max_submit_attempts: int = Field(ge=1, le=5)
    # After an unknown submission outcome, "no trace at the broker" is never concluded sooner.
    settle_seconds: float = Field(ge=0)
    # An exit of unknown outcome is resent only after this many consecutive no-trace lookups
    # spread over at least settle_seconds (an entry or add is never resent).
    exit_no_trace_lookups: int = Field(ge=3, le=20)
    max_intent_age_seconds: int = Field(gt=0)
    max_exit_intent_age_seconds: int = Field(gt=0)
    lookup_horizon_seconds: int = Field(gt=0)
    confirm_attempts: int = Field(ge=1, le=20)
    confirm_wait_seconds: float = Field(ge=0, le=5)


class MockQuote(StrictModel):
    bid: Decimal = Field(gt=0)
    ask: Decimal = Field(gt=0)


class MockConfig(StrictModel):
    account: str = "SIM-PAPER-0001"
    # A static simulated market, republished to the SimBroker every cycle (fresh receipt time).
    quotes: dict[str, MockQuote] = Field(default_factory=dict)


class ShadowConfig(StrictModel):
    """``mode = "shadow"``: real read-only quotes, simulated fills (docs/RUNTIME.md)."""

    # The private IBKR paper connection config, loaded exactly as the paper check loads it
    # (tradingbot.ibkr.config.load_config: 0600 file, owner, no symlink, paper only). Required.
    paper_config: Path
    # The SIMULATED account the shadow broker reports; execution.expected_account must equal it.
    account: str = Field(default="SIM-SHADOW-0001", pattern=r"^SIM-[A-Z0-9-]{1,32}$")


class PaperRuntimeConfig(StrictModel):
    """``mode = "paper"``: the private order config of the ONE paper experiment this mode runs
    (loaded as the order module loads it: 0600 file, owner, paper only; it can only NAME an
    experiment defined in code, and paper mode accepts only ``paper-runtime-1``)."""

    order_config: Path
    # ONE KIND of instruction line per session (the owner's DECIDED 91): "live" (the default:
    # today's behaviour, every line LIVE_API_USER_CONTEXT) or "operator" (every line written by the
    # owner himself through the one writer, scripts/paper_operator_line.py: OPERATOR_AUTHORED).
    # Accepted in paper mode only (the [paper] table is), with these two values only.
    instructions: Literal["live", "operator"] = "live"


class RuntimeConfig(StrictModel):
    mode: Literal["mock", "shadow", "paper"]
    paths: PathsConfig
    source: SourceConfig
    service: ServiceConfig
    policy: MockPolicy
    interpreter: InterpreterConfig = Field(default_factory=InterpreterConfig)
    notify: NotifyConfig = Field(default_factory=NotifyConfig)
    execution: ExecutionSettings
    mock: MockConfig = Field(default_factory=MockConfig)
    shadow: ShadowConfig | None = None
    paper: PaperRuntimeConfig | None = None
    # The SHA-256 of the file ``load_config`` read and parsed (never a key of the file; None for
    # a config parsed in memory). Paper mode records it for the session's approval to name.
    _source_sha256: str | None = PrivateAttr(default=None)

    @property
    def source_sha256(self) -> str | None:
        return self._source_sha256

    @property
    def simulated_account(self) -> str:
        """The simulated broker's account in either mode."""
        return self.shadow.account if self.shadow is not None else self.mock.account

    @property
    def runtime_db(self) -> Path:
        return self.paths.state_dir / "runtime.sqlite3"

    @property
    def execution_db(self) -> Path:
        return self.paths.state_dir / "execution.sqlite3"

    @property
    def replay_db(self) -> Path:
        return self.paths.state_dir / "replay.sqlite3"

    @property
    def broker_db(self) -> Path:
        return self.paths.state_dir / "sim_broker.sqlite3"

    @property
    def heartbeat_file(self) -> Path:
        return self.paths.state_dir / "heartbeat.json"

    @property
    def notification_log(self) -> Path:
        return self.notify.log_file or self.paths.state_dir / "notifications.log"

    @property
    def alerts_file(self) -> Path:
        return self.notify.alerts_file or self.paths.state_dir / "alerts.jsonl"

    @property
    def operator_db(self) -> Path:
        return self.paths.state_dir / "operator.sqlite3"

    @property
    def heartbeat_stale_after(self) -> float:
        explicit = self.service.heartbeat_stale_after_seconds
        return explicit or max(120.0, 10 * self.service.cadence_seconds)


REQUIRED_TABLES = ("paths", "source", "service", "policy", "execution")
# Keys that must be present even where the model has a default; alternatives are accepted
# spellings (MockPolicy's validation aliases).
REQUIRED_KEYS: dict[str, tuple[tuple[str, ...], ...]] = {
    "service": (
        ("cadence_seconds",),
        ("max_backoff_seconds",),
        ("failure_alert_after",),
        ("stuck_after_seconds",),
    ),
    "policy": (
        ("quantity", "quantity_per_open"),
        ("quantity_per_add",),
        ("max_price_deviation_pct", "max_deviation_pct"),
        ("max_spread_pct",),
        ("max_notional_usd",),
        ("max_signal_age_seconds", "max_source_age_seconds"),
        ("max_quote_age_seconds",),
        ("max_instrument_exposure_usd",),
        ("max_aggregate_exposure_usd",),
    ),
    "execution": (
        ("expected_account",),
        ("max_submit_attempts",),
        ("settle_seconds",),
        ("exit_no_trace_lookups",),
        ("max_intent_age_seconds",),
        ("max_exit_intent_age_seconds",),
        ("lookup_horizon_seconds",),
        ("confirm_attempts",),
        ("confirm_wait_seconds",),
    ),
}


def _missing_keys(raw: dict) -> list[str]:
    missing = []
    for table, keys in REQUIRED_KEYS.items():
        values = raw.get(table)
        values = values if isinstance(values, dict) else {}
        missing += [f"{table}.{names[0]}" for names in keys if not any(n in values for n in names)]
    return missing


def _resolve_paths(raw: dict, base: Path) -> None:
    def fix(table: dict | None, *keys: str) -> None:
        if not isinstance(table, dict):
            return
        for key in keys:
            value = table.get(key)
            if isinstance(value, str):
                p = Path(value).expanduser()
                table[key] = str(p if p.is_absolute() else (base / p))

    fix(raw.get("paths"), "state_dir", "halt_file", "mapping_file")
    fix(raw.get("source"), "file", "token_file", "client_file")
    fix(raw.get("interpreter"), "lexicon_path", "review_log_path")
    fix(raw.get("notify"), "log_file", "alerts_file")
    fix(raw.get("shadow"), "paper_config")
    fix(raw.get("paper"), "order_config")


def parse_config(raw: dict, *, base: Path) -> RuntimeConfig:
    if "mode" not in raw:
        raise ConfigError("config has no 'mode'; refusing to start")
    if raw["mode"] not in ACCEPTED_MODES:
        raise ConfigError(
            f"mode {raw['mode']!r} is not accepted by this build; only 'mock' (the simulated "
            "broker), 'shadow' (the simulated broker at read-only real quotes) or 'paper' (the "
            "one named paper experiment) may run"
        )
    _check_mode_tables(raw)
    missing = [t for t in REQUIRED_TABLES if t not in raw]
    if missing:
        raise ConfigError(f"config is missing required table(s): {', '.join(missing)}")
    missing = _missing_keys(raw)
    if missing:
        raise ConfigError(
            "config must set every size, cap, collar, freshness and timing value explicitly; "
            f"missing: {', '.join(missing)}"
        )
    raw = {k: (dict(v) if isinstance(v, dict) else v) for k, v in raw.items()}
    if "risk" in raw["policy"]:
        raise ConfigError("the risk policy is its own [risk] table, never a [policy] key")
    if "risk" in raw:
        # The owner's [risk] table (docs/RISK_GATES.md): complete or refused, field paths only.
        # Absent: the fixed cash baseline.
        if not isinstance(raw["risk"], dict):
            raise ConfigError("[risk] must be a table")
        try:
            raw["policy"]["risk"] = RiskPolicy.from_table(raw.pop("risk"))
        except RiskConfigError as exc:
            raise ConfigError(str(exc)) from None
    _resolve_paths(raw, base)
    try:
        config = RuntimeConfig.model_validate(raw)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()
        )
        raise ConfigError(f"invalid runtime config: {problems}") from None
    problem = delivery_write_path_problem(config)  # None unless the delivery format (C5)
    if problem:
        raise ConfigError(problem)
    return config


def _check_mode_tables(raw: dict) -> None:
    """Shadow mode has its own table and never an invented market; mock mode has no [shadow].
    Paper mode has its own table, a replay-file source, and neither [mock] nor [shadow]; no other
    mode has a [paper] table."""
    if raw["mode"] != "paper" and "paper" in raw:
        raise ConfigError("[paper] is only accepted with mode = \"paper\"")
    source = raw.get("source")
    if raw["mode"] != "paper" and isinstance(source, dict) \
            and source.get("format") == DELIVERY_FORMAT:  # the owner's decision (DECIDED 78)
        raise ConfigError(f"[source] format = \"{DELIVERY_FORMAT}\" (the S&P 500 collector's "
                          "delivery file) is accepted with mode = \"paper\" only")
    if raw["mode"] == "paper":
        _check_paper_tables(raw)
        return
    if raw["mode"] == "mock":
        if "shadow" in raw:
            raise ConfigError("[shadow] is only accepted with mode = \"shadow\"")
        return
    if not isinstance(raw.get("shadow"), dict) or "paper_config" not in raw["shadow"]:
        raise ConfigError("mode = \"shadow\" needs [shadow] paper_config (the private IBKR "
                          "paper connection config); refusing to start")
    if "mock" in raw:
        raise ConfigError("mode = \"shadow\" takes its quotes from the read-only adapter only: "
                          "remove the [mock] table (no invented market, no second account)")
    source = raw.get("source")
    if isinstance(source, dict) and source.get("kind") == "replay" \
            and source.get("compression") is None:
        raise ConfigError("mode = \"shadow\" decides on today's real quotes: a replay source "
                          "needs compression (posts rebased onto the service clock); a historical "
                          "replay would compare old posts with today's market")
    account = raw["shadow"].get("account", ShadowConfig.model_fields["account"].default)
    execution = raw.get("execution")
    if isinstance(execution, dict) and execution.get("expected_account") != account:
        raise ConfigError(f"mode = \"shadow\": execution.expected_account must be the simulated "
                          f"shadow account {account!r}")


def _one_input_problem(raw: dict) -> str | None:
    """ONE INPUT PER SESSION (the owner's DECIDED 100; reply_9, section 2): a paper config that
    names the collector's delivery file together with operator instructions, or None."""
    paper, source = raw.get("paper"), raw.get("source")
    if isinstance(paper, dict) and paper.get("instructions") == "operator" \
            and isinstance(source, dict) and source.get("format") == DELIVERY_FORMAT:
        return DELIVERY_OPERATOR_REFUSED_TEXT
    return None


def _check_paper_tables(raw: dict) -> None:
    if not isinstance(raw.get("paper"), dict) or "order_config" not in raw["paper"]:
        raise ConfigError("mode = \"paper\" needs [paper] order_config (the private order config "
                          "naming the one paper experiment); otherwise only 'mock' or 'shadow' "
                          "may run; refusing to start")
    kind = raw["paper"].get("instructions", "live")
    if not (isinstance(kind, str) and kind in PAPER_INSTRUCTION_KINDS):
        raise ConfigError(f"{PAPER_INSTRUCTIONS_REFUSED}: [paper] instructions is \"live\" (the "
                          "default: lines written live) or \"operator\" (lines the owner writes "
                          f"through scripts/paper_operator_line.py), one kind per session; not "
                          f"{kind!r}")
    problem = _one_input_problem(raw)  # the collector's file never with operator lines
    if problem:
        raise ConfigError(problem)
    interpreter = raw.get("interpreter")
    if kind == "operator" and isinstance(interpreter, dict) \
            and interpreter.get("review_log_path") is not None:
        raise ConfigError(OPERATOR_REVIEW_LOG_REFUSED_TEXT)
    for table in ("mock", "shadow"):
        if table in raw:
            raise ConfigError(f"mode = \"paper\" has no [{table}] table: no invented market, no "
                              "simulated account, no read-only session of its own")
    if "risk" in raw:
        # Review of the simulation change ("before any lock is ever lifted"): the risk gates
        # measure an anchored stop from the stated level, the paper mapping from the live
        # reference. Until they are aligned, paper mode runs without them; the experiment's caps
        # bound every order (one share, 1,000 USD).
        raise ConfigError("mode = \"paper\" takes no [risk] table: the risk gates do not yet "
                          "measure the paper mapping's stop distance; the experiment's caps bound "
                          "every order")
    source = raw.get("source")
    if not (isinstance(source, dict) and source.get("kind") == "replay"):
        raise ConfigError("mode = \"paper\" reads its instructions from a local replay file only "
                          "(source.kind = \"replay\")")
    if "compression" in source:
        raise ConfigError(f"{PAPER_COMPRESSION_REFUSED}: mode = \"paper\" reads every replay "
                          "line at its own time: remove source.compression (it would rebase every "
                          "line onto the service clock, so a line written while the service was "
                          "not reading would look just written and pass the signal-age rule)")


def load_config(path: str | Path | None = None) -> RuntimeConfig:
    """Load and validate the runtime config. Raises ConfigError on anything doubtful."""
    p = Path(path or DEFAULT_CONFIG_PATH).expanduser()
    try:
        data = p.read_bytes()  # read once: the bytes hashed are the bytes parsed
        # Every mode, unchanged: ``Path.read_text`` (the code before paper mode) decodes in text
        # mode with universal newlines, so "\r\n" and a lone "\r" were already read as "\n";
        # reading bytes once needs that translation written out (tests/test_r2p_locks.py).
        text = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        raw = tomllib.loads(text)
    except FileNotFoundError:
        raise ConfigError(f"runtime config not found: {p}") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"runtime config is not valid TOML: {exc}") from None
    config = parse_config(raw, base=p.parent.resolve())
    config._source_sha256 = hashlib.sha256(data).hexdigest()
    return config
