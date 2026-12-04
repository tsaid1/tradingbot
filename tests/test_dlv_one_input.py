"""THE COLLECTOR's FILE FOR THE ONE-SHARE EXPERIMENT ONLY, ONE INPUT PER SESSION (the owner's
DECIDED 100; the runtime reviewer's reply_9 on the combined tree, sections 2, 3 and 6).

The delivery format (``[source] format = "sp500_delivery"``) is refused for any experiment but
``paper-runtime-1``. The runtime config names no experiment (only its private order config's
path), so the refusal sits at the first read of that order config,
``runtime.paper.delivery_problem``, which ``runtime.app.build_service`` calls right after it has
found the ``[paper]`` table: before the delivery file's digest, the state directory, the runtime
store, the build record and any session. The service re-checks it
(``runtime.paper.delivery_source_problem``: a service built in code skips the assembly).
``paper-runtime-1`` with the delivery format is accepted as today.

One input per session: a config that names the delivery format together with operator
instructions (``[paper] instructions = "operator"``) is refused WHEN IT IS PARSED, before any
connection, with a plain sentence (``DELIVERY_FILE_NOT_WITH_OPERATOR_LINES``); again, for a config
built around the parser, by the assembly before anything is built and by ``build_source``, which
can no longer hand a delivery source to an operator session (the reviewer's test).

THE GUARD (the delivery reviewer's reply_5, section 3, and reply_6): the collector's file is read
only as declared. A config of the owner's own format (live or operator, either experiment) whose
source file's first complete line is a delivery line, judged by the delivery source's own parser
(``sources.first_line_is_delivery``), is refused at start (``DELIVERY_FILE_NOT_DECLARED``) by
``runtime.paper.undeclared_delivery_problem``, right after the file's digest and before the state
directory or the runtime store exists; the service re-checks it
(``undeclared_delivery_source_problem``). An empty file, or one with no complete line yet, passes.

The portfolio's own controls are untouched, and the ``posts`` format of both experiments is the
same with these lines as without them (the identity tests: the seams answer None, the code
before the lines). Invented files only; no socket.
"""
from __future__ import annotations

import copy
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from dlv_handoff import AUTHOR, Handoff, event_line

import tradingbot.ibkr_orders.config as order_config_module
import tradingbot.runtime.config as config_module
from tradingbot.ibkr_orders.caps import EXPERIMENTS
from tradingbot.runtime import app as A
from tradingbot.runtime import mock_multi_asset as M
from tradingbot.runtime import paper as P
from tradingbot.runtime.config import (
    DELIVERY_EXPERIMENT_REFUSED,
    DELIVERY_OPERATOR_REFUSED_TEXT,
    DELIVERY_UNDECLARED_REFUSED,
    ConfigError,
    parse_config,
)
from tradingbot.runtime.sources import (
    DeliveryFileSource,
    ReplayFileSource,
    first_line_is_delivery,
)
from tradingbot.runtime.store import RuntimeStore
from tradingbot.source_events import Provenance, SourcePost

PAPER_ACCOUNT = "DU9990001"  # synthetic, the fake TWS's
OTHERS = sorted(set(EXPERIMENTS) - {P.EXPERIMENT_NAME})  # the portfolio and every staged one
MAPPINGS = {P.PORTFOLIO_EXPERIMENT: P.PORTFOLIO_MAPPING_FILE}  # every other: paper-runtime-1's


def write_order_config(root: Path, experiment: str) -> Path:
    """An INVENTED private order config naming ``experiment``, as the harnesses write it."""
    state = root / "orders-state"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    p = root / "paper_orders.toml"
    p.write_text("\n".join([
        'mode = "paper"', 'host = "127.0.0.1"', "port = 7497", "client_id = 7",
        f'account = "{PAPER_ACCOUNT}"', 'tws_profile_ini = "/Users/someone/Jts/jts.ini"',
        'tws_os_user = "someone"', 'read_only_check = "config-read"',
        f'orders = "{experiment}"', f'state_dir = "{state}"']) + "\n")
    os.chmod(p, 0o600)
    return p


def paper_raw(root: Path, experiment: str, *, delivery: bool, instructions: str = "live") -> dict:
    """A ``mode = "paper"`` runtime config of ``experiment`` as TOML would give it: on an invented
    delivery file of the collector, or on the owner's own replay file (``posts``)."""
    root.mkdir(parents=True, exist_ok=True)
    if delivery:
        handoff = Handoff(root / "collector")
        handoff.append(event_line("START_POINT", at="x", mode="WINDOW_START", since_id_set=False),
                       event_line("START", at="2026-12-16T14:59:00Z", test=False))
        source = handoff.source_table()
    else:
        posts = root / "posts.jsonl"
        posts.write_text("", encoding="utf-8")
        os.chmod(posts, 0o600)
        source = {"kind": "replay", "file": str(posts)}
    raw = {"mode": "paper",
           "paths": {"state_dir": str(root / "state"), "halt_file": str(root / "HALT"),
                     "mapping_file": str(MAPPINGS.get(experiment, P.MAPPING_FILE))},
           "source": source, "service": dict(M.SERVICE), "policy": dict(M.POLICY),
           "execution": {**M.EXECUTION, "expected_account": PAPER_ACCOUNT},
           "paper": {"order_config": str(write_order_config(root, experiment))}}
    if instructions != "live":
        raw["paper"]["instructions"] = instructions
    return raw


def paper_config(root: Path, experiment: str, *, delivery: bool, instructions: str = "live"):
    return parse_config(paper_raw(root, experiment, delivery=delivery,
                                  instructions=instructions), base=root)


class Reached(Exception):
    """The assembly went past the refusal's place, to the order session's build."""


# ---------------------------------------------------------------- the delivery file's experiment

@pytest.mark.parametrize("experiment", OTHERS)
def test_the_delivery_format_is_refused_for_any_other_experiment_before_anything_is_built(
        tmp_path, monkeypatch, experiment):
    """The parse cannot know the experiment (the runtime config names only the order config);
    the assembly refuses at its first read, with the code: not even the delivery file's digest is
    taken, no state directory or runtime store is made, no build record is checked, no session is
    built (the portfolio's config never reaches a session)."""
    config = paper_config(tmp_path, experiment, delivery=True)
    calls = []
    monkeypatch.setattr(P, "replay_file_sha256", lambda path: calls.append(("digest", path)))
    monkeypatch.setattr(P, "build_problem", lambda cfg: calls.append(("build record", cfg)))
    monkeypatch.setattr(P, "build_broker", lambda *a, **k: calls.append(("broker", a)))

    def session(cfg):
        calls.append(("session", cfg))
        raise AssertionError("a session was built")

    with pytest.raises(ConfigError) as refused:
        A.build_service(config, session_factory=session)
    message = str(refused.value)
    assert message.startswith(f"paper mode: {DELIVERY_EXPERIMENT_REFUSED}: ")
    assert "the one-share experiment 'paper-runtime-1' only" in message
    assert f"the order config names {experiment!r}" in message
    assert calls == []
    assert not (tmp_path / "state").exists()


def test_the_one_share_experiment_follows_the_delivery_file_as_today(tmp_path, monkeypatch):
    """paper-runtime-1 with the delivery format: no refusal; the assembly goes on, as today, to
    the delivery file's digest and the order session's build (the whole session on the fake SDK
    session: tests/test_dlv_paper.py, unchanged)."""
    config = paper_config(tmp_path, P.EXPERIMENT_NAME, delivery=True)
    assert P.delivery_problem(config) is None
    digests = []
    real = P.replay_file_sha256
    monkeypatch.setattr(P, "replay_file_sha256", lambda path: digests.append(path) or real(path))

    def broker(*args, **kwargs):
        raise Reached

    monkeypatch.setattr(P, "build_broker", broker)
    with pytest.raises(Reached):
        A.build_service(config)
    assert digests == [config.source.file]


def test_an_unreadable_order_config_is_refused_as_the_assembly_refuses_it(tmp_path):
    """With the delivery format the order config is read earlier; a failure to read it is the
    order config's own error, as ``build_broker`` raised it before."""
    config = paper_config(tmp_path, P.PORTFOLIO_EXPERIMENT, delivery=True)
    os.chmod(config.paper.order_config, 0o644)  # readable by others: the loader refuses it
    with pytest.raises(order_config_module.ConfigError) as refused:
        A.build_service(config)
    assert DELIVERY_EXPERIMENT_REFUSED not in str(refused.value)
    assert not (tmp_path / "state").exists()


def _delivery_source(tmp_path: Path) -> DeliveryFileSource:
    handoff = Handoff(tmp_path / "collector")
    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    return DeliveryFileSource(handoff.path, store, clock=lambda: datetime.now(UTC),
                              expected_author_id=AUTHOR)


@pytest.mark.parametrize("experiment", OTHERS)
def test_the_service_refuses_the_delivery_source_with_any_other_binding(tmp_path, experiment):
    """The re-check at the service (a service built in code skips the assembly): a
    ``DeliveryFileSource`` with a binding of any experiment but paper-runtime-1 is refused with
    the code, before the bindings are told apart (the portfolio's acceptance below it unchanged)."""
    binding = SimpleNamespace(experiment=SimpleNamespace(name=experiment))
    problem = P.service_problem(broker=binding, source=_delivery_source(tmp_path),
                                allow_what_if_mapping=False, allow_candidate_lexicon=False)
    assert problem is not None and problem.startswith(f"{DELIVERY_EXPERIMENT_REFUSED}: ")
    assert f"this binding serves {experiment!r}" in problem


def test_the_service_re_check_passes_the_one_share_binding_and_every_other_source(tmp_path):
    one_share = SimpleNamespace(experiment=SimpleNamespace(name=P.EXPERIMENT_NAME))
    assert P.delivery_source_problem(one_share, _delivery_source(tmp_path)) is None
    posts = tmp_path / "posts.jsonl"
    posts.write_text("", encoding="utf-8")
    replay = ReplayFileSource(posts, RuntimeStore(tmp_path / "other.sqlite3"), private=True)
    for name in (*OTHERS, P.EXPERIMENT_NAME, None):
        assert P.delivery_source_problem(SimpleNamespace(experiment=SimpleNamespace(name=name)),
                                         replay) is None


def test_the_service_refuses_the_delivery_source_with_the_portfolio_binding_itself(tmp_path):
    """On the fake SDK session: the portfolio's REAL binding with the collector's file is refused;
    with its own replay file it is accepted exactly as before; paper-runtime-1's real binding
    with the collector's file is accepted as today."""
    pytest.importorskip("ibapi")
    from pf_harness import PortfolioRun
    from r2p_harness import PaperRun

    delivery = _delivery_source(tmp_path / "delivery")
    with PortfolioRun(tmp_path / "portfolio") as run:
        kwargs = {"allow_what_if_mapping": False, "allow_candidate_lexicon": False}
        refused = P.service_problem(broker=run.broker, source=delivery, **kwargs)
        assert refused == (f"{DELIVERY_EXPERIMENT_REFUSED}: the S&P 500 collector's delivery file "
                           "is the source of the one-share experiment 'paper-runtime-1' only; "
                           "this binding serves 'paper-portfolio-1'")
        assert P.service_problem(broker=run.broker, source=run.service.source, **kwargs) is None
    handoff = Handoff(tmp_path / "one-share" / "collector")
    handoff.append(event_line("START_POINT", at="x", mode="WINDOW_START", since_id_set=False),
                   event_line("START", at="2026-12-16T14:59:00Z", test=False))
    with PaperRun(tmp_path / "one-share" / "runtime", source=handoff.source_table()) as run:
        assert isinstance(run.service.source, DeliveryFileSource)
        assert P.service_problem(broker=run.broker, source=run.service.source,
                                 allow_what_if_mapping=False, allow_candidate_lexicon=False) is None


# ---------------------------------------------------------------- one input per session

@pytest.mark.parametrize("experiment", [P.EXPERIMENT_NAME, P.PORTFOLIO_EXPERIMENT])
def test_the_delivery_format_with_operator_lines_is_refused_when_the_config_is_parsed(
        tmp_path, monkeypatch, experiment):
    """Refused when the config is parsed, before any connection, with a plain sentence: the order
    config is not even read, no state directory is made."""
    read = []
    monkeypatch.setattr(order_config_module, "load_order_config", lambda *a: read.append(a))
    raw = paper_raw(tmp_path, experiment, delivery=True, instructions="operator")
    with pytest.raises(ConfigError) as refused:
        parse_config(raw, base=tmp_path)
    assert str(refused.value) == DELIVERY_OPERATOR_REFUSED_TEXT == (
        "DELIVERY_FILE_NOT_WITH_OPERATOR_LINES: a session reads one input: the S&P 500 "
        "collector's delivery file ([source] format = \"sp500_delivery\") or the owner's own "
        "operator lines ([paper] instructions = \"operator\"), never both; refusing to start")
    assert read == []
    assert not (tmp_path / "state").exists()


def test_build_source_never_hands_a_delivery_source_to_an_operator_session(tmp_path):
    """The reviewer's test (reply_9, sections 2 and 6). A config built around the parser that names
    the delivery file AND operator instructions: ``build_source`` refuses it with the code (it
    can no longer hand it a ``DeliveryFileSource``), and ``build_service`` refuses it before
    anything is built or connected. The live session on the same file gets its source as today."""
    live = paper_config(tmp_path, P.EXPERIMENT_NAME, delivery=True)
    operator = live.model_copy(update={"paper": live.paper.model_copy(
        update={"instructions": "operator"})})
    assert P.instructions(operator) == P.INSTRUCTIONS_OPERATOR
    (tmp_path / "elsewhere").mkdir()
    store = RuntimeStore(tmp_path / "elsewhere" / "runtime.sqlite3")
    with pytest.raises(ConfigError) as refused:
        A.build_source(operator, store)
    assert str(refused.value) == DELIVERY_OPERATOR_REFUSED_TEXT
    assert isinstance(A.build_source(live, store), DeliveryFileSource)
    sessions = []
    with pytest.raises(ConfigError) as early:
        A.build_service(operator, session_factory=lambda cfg: sessions.append(cfg))
    assert str(early.value) == f"paper mode: {DELIVERY_OPERATOR_REFUSED_TEXT}"
    assert sessions == []
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize(("delivery", "instructions"),
                         [(False, "live"), (False, "operator"), (True, "live")])
@pytest.mark.parametrize("experiment", [P.EXPERIMENT_NAME, P.PORTFOLIO_EXPERIMENT])
def test_the_parse_is_the_same_with_the_line_for_every_config_it_accepted(
        tmp_path, monkeypatch, experiment, delivery, instructions):
    """Identity at the parse: every config accepted before (the posts format of both experiments,
    either kind; the delivery format live) parses to the same config with the line."""
    raw = paper_raw(tmp_path, experiment, delivery=delivery, instructions=instructions)
    after = parse_config(copy.deepcopy(raw), base=tmp_path).model_dump()
    monkeypatch.setattr(config_module, "_one_input_problem", lambda raw: None)
    before = parse_config(copy.deepcopy(raw), base=tmp_path).model_dump()
    assert after == before


# ---------------------------------------------------------------- the guard: read only as declared

def collector_raw(root: Path, experiment: str, instructions: str, *, lines=None) -> tuple:
    """A config of the owner's own format (no ``format`` key) whose ``[source] file`` is the
    collector's delivery file, with its STATE DIRECTORY CONFIGURED INSIDE that file's folder (the
    case the delivery reviewer's reply_6 names). ``lines``: the file's lines (default: the
    collector's START_POINT and START)."""
    handoff = Handoff(root / "collector")
    handoff.append(*(lines if lines is not None else (
        event_line("START_POINT", at="x", mode="WINDOW_START", since_id_set=False),
        event_line("START", at="2026-12-16T14:59:00Z", test=False))))
    raw = paper_raw(root, experiment, delivery=False, instructions=instructions)
    raw["source"] = {"kind": "replay", "file": str(handoff.path)}
    raw["paths"]["state_dir"] = str(handoff.folder / "state")
    return raw, handoff


@pytest.mark.parametrize("instructions", ["live", "operator"])
@pytest.mark.parametrize("experiment", [P.EXPERIMENT_NAME, P.PORTFOLIO_EXPERIMENT])
def test_the_collectors_file_named_without_its_format_is_refused_before_anything_is_written(
        tmp_path, monkeypatch, experiment, instructions):
    """THE GUARD (the delivery reviewer's reply_5, section 3, and reply_6): a config of the
    owner's own format, live or operator, either experiment, that names the collector's file is
    refused at start with the code: no state directory and no runtime store (the state directory
    is configured INSIDE the delivery file's folder, and the folder holds only the delivery file
    after the refusal), no build record, no broker, no session. The parse accepts it (the
    write-path rule is the delivery format's), so the assembly is where it is refused."""
    raw, handoff = collector_raw(tmp_path, experiment, instructions)
    config = parse_config(raw, base=tmp_path)
    calls = []
    monkeypatch.setattr(P, "build_problem", lambda cfg: calls.append(("build record", cfg)))
    monkeypatch.setattr(P, "build_broker", lambda *a, **k: calls.append(("broker", a)))

    def session(cfg):
        calls.append(("session", cfg))
        raise AssertionError("a session was built")

    with pytest.raises(ConfigError) as refused:
        A.build_service(config, session_factory=session)
    assert str(refused.value) == f"paper mode: {P._undeclared_delivery_text(handoff.path)}"
    assert str(refused.value).startswith(
        f"paper mode: {DELIVERY_UNDECLARED_REFUSED}: name the owner's own replay file as [source] "
        "file, or, for a session of 'paper-runtime-1' on the S&P 500 collector's file, declare it")
    assert calls == []
    assert not config.paths.state_dir.exists() and not config.runtime_db.exists()
    assert sorted(p.name for p in handoff.folder.iterdir()) == ["delivery.jsonl"]


def _post_line() -> bytes:
    """A line of the owner's own posts format (``SourcePost``), invented."""
    now = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
    post = SourcePost(source_id="9001", post_id="9001", revision=1, author_id=M.AUTHOR,
                      verified_author=True, text="We are now long $SPX, 6800 now.",
                      text_complete=True, published_at=now, received_at=now,
                      provenance=Provenance.LIVE_API_USER_CONTEXT)
    return post.model_dump_json().encode() + b"\n"


def test_a_delivery_line_is_judged_by_the_delivery_sources_own_parser():
    """``sources.first_line_is_delivery`` asks ``scan_delivery``: the first complete line that is
    not blank, read without a stop, is a delivery line (an event, the heartbeat, a post); a line
    of the owner's formats names no delivery kind. A line not complete yet is not judged."""
    start = json.dumps(event_line("START", at="2026-12-16T14:59:00Z", test=False)).encode()
    alive = json.dumps({"kind": "ALIVE", "at": "x"}).encode()
    assert first_line_is_delivery(start + b"\n")
    assert first_line_is_delivery(alive + b"\n")
    assert first_line_is_delivery(b"\n\n" + start + b"\n")  # blank lines are not the first line
    assert not first_line_is_delivery(b"")
    assert not first_line_is_delivery(start)  # no complete line yet: a write in progress
    assert not first_line_is_delivery(_post_line())
    assert not first_line_is_delivery(b"not json\n" + start + b"\n")  # only the first is judged


def test_a_delivery_post_as_the_first_line_is_refused_too(tmp_path):
    """A file whose first line is one of the collector's POST lines (no event line before it)."""
    from dlv_handoff import post_line, snowflake

    at = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
    raw, handoff = collector_raw(tmp_path, P.EXPERIMENT_NAME, "live",
                                 lines=[post_line(snowflake(at, 1), at, at, text="Invented.")])
    config = parse_config(raw, base=tmp_path)
    assert P.undeclared_delivery_problem(config) == P._undeclared_delivery_text(handoff.path)


def _owners_file(tmp_path: Path, shape: str) -> tuple:
    raw = paper_raw(tmp_path, P.EXPERIMENT_NAME, delivery=False,
                    instructions="operator" if shape == "an operator file" else "live")
    path = Path(raw["source"]["file"])
    if shape == "no complete line yet":
        path.write_bytes(json.dumps(event_line("START", at="x", test=False)).encode())
    elif shape == "a post first":
        path.write_bytes(_post_line())
    elif shape == "an operator file":
        from tradingbot.runtime.operator_lines import append_line
        append_line(path, "We are now long $SPX, 6800 now.")  # the one writer's first line
    os.chmod(path, 0o600)
    return raw, path


@pytest.mark.parametrize("shape", ["an empty file", "no complete line yet", "a post first",
                                   "an operator file"])
def test_every_file_the_owners_formats_can_read_passes_the_guard(tmp_path, monkeypatch, shape):
    """INERT for the owner's own files: an empty file, one whose first line is not complete yet,
    one whose first line is a post, an operator file whose first line is the writer's. The guard
    answers None and the assembly goes on, as before, to the state directory and the order
    session."""
    raw, path = _owners_file(tmp_path, shape)
    config = parse_config(raw, base=tmp_path)
    assert P.undeclared_delivery_problem(config) is None
    assert P.undeclared_delivery_source_problem(
        ReplayFileSource(path, RuntimeStore(tmp_path / "re-check.sqlite3"), private=True)) is None

    def broker(*args, **kwargs):
        raise Reached

    monkeypatch.setattr(P, "build_broker", broker)
    with pytest.raises(Reached):
        A.build_service(config)
    assert config.paths.state_dir.exists()


def test_the_service_re_checks_the_guard_for_a_service_built_in_code(tmp_path):
    """A service built in code skips the assembly: ``service_problem`` refuses a replay or
    operator source on the collector's file (before the bindings are told apart); a file it
    cannot read there, or one not the user's own, is left to its reader (None, as before)."""
    from tradingbot.runtime.operator_lines import OperatorLineSource

    handoff = Handoff(tmp_path / "collector")
    handoff.append(event_line("START", at="2026-12-16T14:59:00Z", test=False))
    one_share = SimpleNamespace(experiment=SimpleNamespace(name=P.EXPERIMENT_NAME))
    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    kwargs = {"allow_what_if_mapping": False, "allow_candidate_lexicon": False}
    live = ReplayFileSource(handoff.path, store, private=True)
    assert P.service_problem(broker=one_share, source=live, **kwargs) \
        == P._undeclared_delivery_text(handoff.path)
    operator = OperatorLineSource(handoff.path, store)
    assert P.service_problem(broker=one_share, source=operator, instructions="operator",
                             **kwargs) == P._undeclared_delivery_text(handoff.path)
    assert P.undeclared_delivery_source_problem(_delivery_source(tmp_path / "declared")) is None
    os.chmod(handoff.path, 0o644)  # not the user's own any more: its reader refuses it
    assert P.undeclared_delivery_source_problem(live) is None
    assert P.undeclared_delivery_source_problem(object.__new__(ReplayFileSource)) is None  # no
    # file: a stand-in whose type alone is checked (tests/test_pf_binding.py builds one)


@pytest.mark.parametrize("instructions", ["live", "operator"])
def test_a_collector_file_empty_at_start_passes_and_nothing_written_to_it_later_is_acted_on(
        tmp_path, instructions):
    """What the guard leaves (the delivery reviewer's reply_6): an EMPTY collector file passes at
    start (nothing to judge). What the collector writes to it later is acted on by no other
    format: on the fake SDK session, a live session's replay reader fails at its first line at
    every poll, and an operator session's reader refuses every line (none is the writer's chain);
    a publisher's entry delivered there is never decided, nothing is sent."""
    pytest.importorskip("ibapi")
    from datetime import timedelta

    from dlv_handoff import post_line, snowflake
    from r2p_harness import ENTRY_TEXT, PaperRun

    handoff = Handoff(tmp_path / "collector")  # empty: the collector has not started yet
    source = {"kind": "replay", "file": str(handoff.path)}  # no format: the owner's own kind
    with PaperRun(tmp_path / "runtime", source=source, instructions=instructions) as run:
        run.cycle()
        run.advance(1)
        now = run.clock()
        handoff.append(event_line("START_POINT", at="x", mode="WINDOW_START", since_id_set=False),
                       event_line("START", at="2026-12-16T14:59:00Z", test=False),
                       post_line(snowflake(now - timedelta(seconds=1), 1),
                                 now - timedelta(seconds=1), now, text=ENTRY_TEXT))
        run.delivered()
        run.cycle()
        run.cycles(3)
        assert run.service.store.signals() == [] and run.frames() == [] and run.ledger() == []
        events = [e["event"] for e in run.service.store.events()]
        if instructions == "operator":
            assert {P.OPERATOR_LINE_REFUSED, "PAPER_OPERATOR_CHAIN_BROKEN"} & set(events), events
        else:
            assert "SOURCE_FAILURE" in [k for k, _, _ in run.notifier.sent], events


# ---------------------------------------------------------------- the posts format: untouched

@pytest.mark.parametrize("instructions", ["live", "operator"])
@pytest.mark.parametrize("experiment", [P.EXPERIMENT_NAME, P.PORTFOLIO_EXPERIMENT])
def test_the_posts_format_reads_no_order_config_and_is_never_refused(tmp_path, monkeypatch,
                                                                     experiment, instructions):
    """The owner's own replay file, either experiment, either kind: ``delivery_problem`` answers
    None at once and never reads the order config."""
    config = paper_config(tmp_path, experiment, delivery=False, instructions=instructions)
    read = []
    monkeypatch.setattr(order_config_module, "load_order_config", lambda *a: read.append(a))
    assert P.delivery_problem(config) is None
    assert read == []


def without_the_lines(m) -> None:
    """The seams of the delivery side's start checks: the assembly's refusal, the service's
    re-check, the parse's one-input check and the guard with its re-check answer None (the code
    before the lines; ``build_source``'s line sits in the delivery branch, which a posts config
    never reaches)."""
    m.setattr(P, "delivery_problem", lambda config: None)
    m.setattr(P, "delivery_source_problem", lambda broker, source: None)
    m.setattr(config_module, "_one_input_problem", lambda raw: None)
    m.setattr(P, "undeclared_delivery_problem", lambda config: None)
    m.setattr(P, "undeclared_delivery_source_problem", lambda source: None)


NOT_HELD = ("Closing our $GLD long.", "Raising our $GLD stop to 180.")  # no mapping's family


# The portfolio harness lets the clock flow inside a cycle (its decisions are pinned only from the
# execution quote's read on): two runs of the SAME code differ in these measured times, and in the
# campaign journal's hash chain over them (DLV_scratch/dlv5/identity_keys.py). They are masked;
# everything else is compared as it is. An operator file's id is new for every file: masked too.
MEASURED = frozenset({"age_seconds", "age_seconds_measured_after_the_check", "deadline",
                      "first_start_at", "judged_at", "measured_at", "published_at", "received_at",
                      "room_seconds", "slack_ms_measured_after_the_check"})


def _masked(detail: dict, keys: frozenset) -> dict:
    return {k: ("<measured>" if k in keys else v) for k, v in detail.items()}


def _portfolio_outcome(folder: Path) -> dict:
    """paper-portfolio-1 on its posts: an exit while flat, an opening, a stop move, two refused
    exits of families not mapped, a late close refused by the age rule, the close; an hour on."""
    from pf_harness import CLOSE, OPEN_A, RAISE_A, PortfolioRun

    with PortfolioRun(folder) as run:
        run.cycle()
        run.advance(1)
        for text, age in ((CLOSE, 0.0), (OPEN_A, 0.0), (RAISE_A, 0.0), *((t, 0.0) for t in NOT_HELD),
                          (CLOSE, 3600.0), (CLOSE, 0.0)):
            run.post(text, age=age)
            run.cycle()
            run.cycles(2)
        run.cycles(3, every=3600.0)
        store = run.service.store
        result = {"sent": list(run.notifier.sent),
                  "alerts": [(a["key"], a["kind"], a["detail"], a["resolved_at"] is None,
                              a["notified"]) for a in store.alerts()],
                  "decisions": [(d["action"], d["status"], d["reasons"]) for d in run.decisions()],
                  "events": [(e["event"], _masked(e["detail"], MEASURED))
                             for e in store.events()],
                  # a fill's broker execution time is measured too (the fake stamps it from the
                  # flowing clock; the review of f0d9fef: it crossed a second between two runs)
                  "journal": [_masked(line, frozenset({"at", "created_at", "hash", "prev",
                                                       *(("time",) if "exec_id" in line else ())}))
                              for line in run.journal_lines()],
                  "ledger": run.ledger()}
    return json.loads(json.dumps(result, default=str).replace(str(folder), "<folder>"))


def _one_share_outcome(folder: Path, instructions: str) -> dict:
    """paper-runtime-1 on its posts (live), or on the owner's operator lines: an exit while flat,
    the share opened, a refused reduction, three refused exits of families not held; an hour on."""
    from r2p_harness import CLOSE_TEXT, ENTRY_TEXT, PaperRun

    with PaperRun(folder, instructions=instructions) as run:
        say = run.post if instructions == "live" else run.write
        run.cycle()
        run.advance(1)
        for text in (CLOSE_TEXT, ENTRY_TEXT, "Selling half of our $SPX long here.",
                     "Closing our $TLT long.", *NOT_HELD):
            say(text)
            run.cycle()
            run.cycles(2)
        run.cycles(3, every=3600.0)
        store = run.service.store
        result = {"sent": list(run.notifier.sent),
                  "alerts": [(a["key"], a["kind"], a["detail"], a["resolved_at"] is None,
                              a["notified"]) for a in store.alerts()],
                  "decisions": [(d["action"], d["status"], d["reasons"]) for d in run.decisions()],
                  "events": [(e["event"], e["detail"]) for e in store.events()],
                  "frames": len(run.frames()), "ledger": run.ledger()}
    text = json.dumps(result, default=str).replace(str(folder), "<folder>")
    return json.loads(re.sub(r"op-[0-9a-f]{32}-", "op-<the file's id>-", text))


SESSIONS = {"paper-portfolio-1 on posts": lambda folder: _portfolio_outcome(folder),
            "paper-runtime-1 on posts": lambda folder: _one_share_outcome(folder, "live"),
            "paper-runtime-1 on operator lines": lambda folder: _one_share_outcome(folder,
                                                                                   "operator")}


@pytest.mark.parametrize("session", sorted(SESSIONS))
def test_the_posts_format_is_the_same_with_the_lines(tmp_path, monkeypatch, session):
    """Identity, on the fake SDK session: every notification (kind, title, message), alert,
    decision, journal event (and the portfolio's campaign journal, or the frames sent) is the
    same with this change's lines as without them."""
    pytest.importorskip("ibapi")
    with monkeypatch.context() as m:
        without_the_lines(m)
        before = SESSIONS[session](tmp_path / "before")
    after = SESSIONS[session](tmp_path / "after")
    assert after["decisions"], after
    assert after == before
