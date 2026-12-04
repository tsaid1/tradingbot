"""Wiring: build the source, the simulated broker, the notifier and the service from a config.

``mode = "mock"``: the ``SimBroker`` on a static invented market. ``mode = "shadow"``: the
``ShadowBroker`` (the same strict ``SimBroker`` for every order, fill, position and the account,
with real quotes from ONE read-only IBKR session). Neither builds an order-capable broker.
``mode = "paper"`` (DECIDED 72; NOT authorized to run; the owner approves each session): the ONE
named experiment's order-capable binding, built by ``runtime.paper.build_broker`` from the private
order config (``[paper] order_config``), and nothing else."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from tradingbot.execution.shadow_broker import ShadowStartRefused, build_shadow_broker
from tradingbot.execution.sim_broker import SimBroker
from tradingbot.models import AssetClass, Instrument
from tradingbot.runtime import paper
from tradingbot.runtime.config import (
    DELIVERY_FORMAT,
    DELIVERY_OPERATOR_REFUSED_TEXT,
    ConfigError,
    ReplaySourceConfig,
    RuntimeConfig,
    delivery_write_path_problem,
)
from tradingbot.runtime.mapping import FamilyMapping, MappingPolicy
from tradingbot.runtime.notify import ChannelContext, Notifier, build_channels
from tradingbot.runtime.operator_lines import OperatorLineSource
from tradingbot.runtime.service import SHADOW_CANDIDATE_REFUSED, RuntimeService
from tradingbot.runtime.sources import (
    DeliveryFileSource,
    FileTokenStore,
    HttpTransport,
    ReplayFileSource,
    SourceAdapter,
    UrllibTransport,
    XTimelineSource,
    load_client_credentials,
)
from tradingbot.runtime.store import RuntimeStore


def with_replay_source(config: RuntimeConfig, file: str | Path) -> RuntimeConfig:
    """``--source replay:<file>``: the same config with a replay source (compression and lag kept
    when the configured source is itself a replay)."""
    current = config.source
    keep = (
        {
            "compression": current.compression,
            "lag_seconds": current.lag_seconds,
            "expected_author_id": current.expected_author_id,
        }
        if isinstance(current, ReplaySourceConfig)
        else {}
    )
    source = ReplaySourceConfig(kind="replay", file=Path(file).expanduser().resolve(), **keep)
    return config.model_copy(update={"source": source})


def build_source(
    config: RuntimeConfig,
    store: RuntimeStore,
    *,
    clock: Callable[[], datetime] | None = None,
    transport: HttpTransport | None = None,
) -> SourceAdapter:
    src = config.source
    if isinstance(src, ReplaySourceConfig):
        if not src.file.exists():
            raise ConfigError(f"replay file not found: {src.file}")
        if src.format == DELIVERY_FORMAT:  # the collector's handoff (DECIDED 76): always private
            if config.mode != paper.PAPER_MODE:  # paper mode only (DECIDED 78)
                raise ConfigError(f"the {DELIVERY_FORMAT} source runs in paper mode only")
            problem = delivery_write_path_problem(config)  # again, for a config built around
            if problem:  # the parser (C5)
                raise ConfigError(problem)
            if paper.instructions(config) == paper.INSTRUCTIONS_OPERATOR:  # one input per
                raise ConfigError(DELIVERY_OPERATOR_REFUSED_TEXT)  # session (DECIDED 100), again
            return DeliveryFileSource(src.file, store, clock=clock,
                                      expected_author_id=src.expected_author_id,
                                      rehearsal=src.rehearsal)  # N3: false unless marked
        if config.mode == paper.PAPER_MODE \
                and paper.instructions(config) == paper.INSTRUCTIONS_OPERATOR:
            # an operator session: the one writer's chain, read private (runtime.operator_lines)
            return OperatorLineSource(src.file, store, clock=clock)
        return ReplayFileSource(
            src.file,
            store,
            clock=clock,
            compression=src.compression,
            expected_author_id=src.expected_author_id,
            private=config.mode == paper.PAPER_MODE,  # checked again at every poll
        )
    return XTimelineSource(
        author_id=src.author_id,
        token_store=FileTokenStore(src.token_file),
        client=load_client_credentials(src.client_file),
        transport=transport or UrllibTransport(),
        store=store,
        clock=clock,
        max_results=src.max_results,
        max_pages=src.max_pages,
    )


def build_notifier(config: RuntimeConfig, clock=None) -> Notifier:
    """The configured channels (``[notify] channels``; ``macos = true`` adds ``macos``)."""
    names = list(config.notify.channels)
    if config.notify.macos and "macos" not in names:
        names.append("macos")
    ctx = ChannelContext(
        log_file=config.notification_log, alerts_file=config.alerts_file, clock=clock
    )
    try:
        return build_channels(names, ctx)
    except ValueError as exc:
        raise ConfigError(str(exc)) from None


def shadow_watch_list(config: RuntimeConfig) -> list[Instrument]:
    """The execution instruments of the approved, executable stock and ETF families: their
    streams are opened at start so a post does not meet a cold stream."""
    policy = MappingPolicy.from_toml(config.paths.mapping_file)
    out = []
    for entry in policy.entries.values():
        x = getattr(entry, "execution", None)
        if isinstance(entry, FamilyMapping) and entry.executable and x is not None \
                and x.sec_type == "STK":
            out.append(Instrument(asset_class=AssetClass(x.asset_class), symbol=x.symbol,
                                  exchange=x.exchange))
    return out


SHADOW_MARKER = "shadow_state_dir"
PAPER_MARKER = "paper_state_dir"
# One kind of instruction line per state directory (the interpreter's book, the cursor and the
# journal of an operator session are never a live session's): set by an operator session.
OPERATOR_MARKER = "paper_operator_state_dir"


def _check_state_dir_mode(config: RuntimeConfig, store: RuntimeStore) -> None:
    """A state directory holds one mode's simulated history: shadow positions are keyed by real
    contract ids, mock positions by invented ones. Never mix them. Paper mode (a paper account's
    real orders) has a state directory of its own, used by no other mode."""
    marked = store.get(SHADOW_MARKER) is not None
    paper_marked = store.get(PAPER_MARKER) is not None
    used = int(store.get("cycles", 0) or 0) > 0
    if config.mode != paper.PAPER_MODE and paper_marked:
        raise ConfigError(f"this state_dir was used in paper mode; give {config.mode} mode its own")
    if config.mode == paper.PAPER_MODE and used and not paper_marked:
        raise ConfigError("this state_dir was used in another mode; give paper mode its own")
    if config.mode == paper.PAPER_MODE and marked:  # shadow-marked, even with no cycle run
        raise ConfigError("this state_dir was used in shadow mode; give paper mode its own")
    if config.mode == "shadow" and used and not marked:
        raise ConfigError("this state_dir was used in mock mode; give shadow mode its own")
    if config.mode == "mock" and marked:
        raise ConfigError("this state_dir was used in shadow mode; give mock mode its own")
    if config.mode == paper.PAPER_MODE:
        operator = paper.instructions(config) == paper.INSTRUCTIONS_OPERATOR
        operator_marked = store.get(OPERATOR_MARKER) is not None
        if operator and paper_marked and not operator_marked:
            raise ConfigError("this state_dir was used by a paper session acting on live lines; "
                              "give a session of operator-authored lines its own")
        if not operator and operator_marked:
            raise ConfigError("this state_dir was used by a paper session acting on "
                              "operator-authored lines; give a session of live lines its own")


def build_service(
    config: RuntimeConfig,
    *,
    clock: Callable[[], datetime] | None = None,
    transport: HttpTransport | None = None,
    notifier: Notifier | None = None,
    session_factory=None,
    allow_candidate_lexicon: bool = False,
) -> RuntimeService:
    """``session_factory`` (tests only). Shadow mode: builds the read-only ``IbkrSession`` from the
    paper config; whatever it returns must be exactly an ``IbkrSession`` or the start is refused.
    Paper mode: builds the order session from the order config; ``runtime.paper.build_broker``
    refuses anything but the order module's own session class."""
    if config.mode not in ("mock", "shadow", paper.PAPER_MODE):
        raise ConfigError("only mock mode or shadow mode may run, or paper mode on the one "
                          "named paper experiment")
    if allow_candidate_lexicon and config.mode == "shadow":  # refused before any session opens
        raise ConfigError(SHADOW_CANDIDATE_REFUSED)
    if config.mode == paper.PAPER_MODE:  # refused before any session opens
        if allow_candidate_lexicon:
            raise ConfigError("a candidate lexicon never runs in paper mode")
        if getattr(config, "paper", None) is None:
            raise ConfigError("paper mode needs its [paper] table")
        problem = paper.delivery_problem(config)  # the collector's file: paper-runtime-1 only
        if problem:  # (DECIDED 100), first: before anything is built or connected
            raise ConfigError(f"paper mode: {problem}")
        try:  # the instruction source: the user's own file, not readable by others (0600)
            paper.replay_file_sha256(config.source.file)
            # THE GUARD: the collector's file named without its format, refused before anything
            # is written (the state directory and the runtime store come after it)
            problem = paper.undeclared_delivery_problem(config)
        except paper.PaperStartRefused as exc:
            raise ConfigError(f"paper mode: {exc}") from None
        if problem:
            raise ConfigError(f"paper mode: {problem}")
    config.paths.state_dir.mkdir(parents=True, exist_ok=True)
    if config.interpreter.lexicon_path is not None and not config.interpreter.lexicon_path.exists():
        raise ConfigError("interpreter.lexicon_path is set but the file does not exist")
    store = RuntimeStore(config.runtime_db)
    _check_state_dir_mode(config, store)
    if config.mode == "mock":
        broker = SimBroker(config.broker_db, account=config.mock.account, clock=clock)
    elif config.mode == paper.PAPER_MODE:
        delivery = getattr(config.source, "format", None) == DELIVERY_FORMAT  # (C5)
        try:
            broker = paper.build_broker(config.paper.order_config,
                                        state_dir=config.paths.state_dir,
                                        session_factory=session_factory,
                                        refuse_inside=config.source.file.parent if delivery
                                        else None)
        except paper.PaperStartRefused as exc:
            raise ConfigError(f"paper mode: {exc}") from None
    else:
        if config.shadow is None:
            raise ConfigError("shadow mode needs its [shadow] table")
        try:
            broker = build_shadow_broker(
                sim_db=config.broker_db, account=config.shadow.account,
                paper_config=config.shadow.paper_config, clock=clock,
                watch=shadow_watch_list(config), session_factory=session_factory)
        except ShadowStartRefused as exc:
            raise ConfigError(f"shadow mode: {exc}") from None
    try:
        source = build_source(config, store, clock=clock, transport=transport)
        service = RuntimeService(
            config,
            source=source,
            broker=broker,
            notifier=notifier or build_notifier(config, clock),
            clock=clock,
            store=store,
            allow_candidate_lexicon=allow_candidate_lexicon,
        )
    except BaseException:
        if config.mode in ("shadow", paper.PAPER_MODE):
            broker.close()
        raise
    if config.mode == "shadow":
        store.put(SHADOW_MARKER, True, service.clock())
    if config.mode == paper.PAPER_MODE:
        store.put(PAPER_MARKER, True, service.clock())
        if paper.instructions(config) == paper.INSTRUCTIONS_OPERATOR:
            store.put(OPERATOR_MARKER, True, service.clock())
    return service
