"""THE SHARED LINES of the delivery path's before-session items (the review of 1a02580, C1 to C8),
each inert for every other source, format and mode: the same alerts, notifications and journal
with the line as without it. Invented posts only; no socket, no private folder.

``RuntimeService._raise_source_conditions``: a source that names conditions of its own
(``alert_conditions``; only the collector's delivery file does) has them alerted in plain words,
and its one-off events (``alert_events``: the resume notification) notified once each; for every
other source nothing is raised, notified or resolved.

``paper.build_broker(..., refuse_inside=...)`` (C5): with the delivery format only, the order
config's state directory may not lie in the delivery file's folder; refused as soon as that
config is read, before the build record and any session. Every other source passes None.

THE REHEARSAL MARK (N3, the review of d68dd24): ``[source] rehearsal`` (``ReplaySourceConfig``),
false by default, refused for every other format; ``paper.session_inputs`` names it for the
delivery format only, and ``scripts/run_service.py``'s start message adds a line when it is set."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from runtime_harness import CLOSE, ENTRY, RAISE_STOP, Runtime, post

from tradingbot.runtime import service as S
from tradingbot.runtime.sources import ReplayFileSource, XTimelineSource


class NamingSource(ReplayFileSource):
    """TEST-ONLY: a replay file that names one condition while ``named`` holds its message."""

    named: str | None = None

    def alert_conditions(self) -> dict:
        if self.named is None:
            return {}
        return {"TEST:ONE": ("TEST_CONDITION", "A test condition", self.named)}


def test_a_condition_the_source_names_is_alerted_once_kept_open_and_resolved(tmp_path):
    rt = Runtime(tmp_path, [post("9101", 0, ENTRY)])
    src = NamingSource(rt.config.source.file, rt.store, clock=rt.clock.now, compression=1.0)
    rt.restart(source=src)
    src.named = "what happened, which file, what the runtime did, what to do"
    rt.run(3)
    named = [m for m in rt.notifier.sent if m[0] == "TEST_CONDITION"]
    assert named == [("TEST_CONDITION", "A test condition", src.named)]  # at once, then not again
    (alert,) = rt.store.open_alerts_under(S.SOURCE_CONDITION_PREFIX)
    assert (alert["key"], alert["kind"]) == ("SOURCE_CONDITION:TEST:ONE", "TEST_CONDITION")
    rt.clock.advance(rt.config.notify.realert_seconds)
    rt.run(1)
    assert [t for k, t, _ in rt.notifier.sent if k == "TEST_CONDITION"] == [
        "A test condition", "Still open: A test condition"]
    src.named = None  # no longer named: resolved, and nothing else under the prefix
    rt.run(1)
    assert rt.store.open_alerts_under(S.SOURCE_CONDITION_PREFIX) == []
    assert [k for k, _, _ in rt.notifier.sent].count("TEST_CONDITION") == 2


def test_no_other_source_names_conditions():
    for cls in (ReplayFileSource, XTimelineSource):
        assert not hasattr(cls, "alert_conditions") and not hasattr(cls, "alert_events")


class TellingSource(NamingSource):
    """TEST-ONLY: also hands out one-off events, each once (``alert_events``)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.pending: list[tuple[str, str, str, str]] = []

    def alert_events(self) -> list:
        out, self.pending = self.pending, []
        return out


def test_a_one_off_event_the_source_names_is_notified_once_and_kept_in_the_history(tmp_path):
    rt = Runtime(tmp_path, [post("9101", 0, ENTRY)])
    src = TellingSource(rt.config.source.file, rt.store, clock=rt.clock.now, compression=1.0)
    rt.restart(source=src)
    rt.run(1)
    src.pending.append(("TEST:DONE:1", "TEST_EVENT", "A one-off fact", "what happened, once"))
    rt.run(2)
    assert [m for m in rt.notifier.sent if m[0] == "TEST_EVENT"] == [
        ("TEST_EVENT", "A one-off fact", "what happened, once")]
    (alert,) = [a for a in rt.store.alerts() if a["kind"] == "TEST_EVENT"]
    assert alert["key"] == "EVENT:SOURCE_CONDITION:TEST:DONE:1"
    assert alert["resolved_at"] is not None and alert["notified"] == 1  # history, resolved
    rt.clock.advance(rt.config.notify.realert_seconds)
    rt.run(2)
    assert [k for k, _, _ in rt.notifier.sent].count("TEST_EVENT") == 1  # never re-sent


class KeepingSource(NamingSource):
    """TEST-ONLY: hands out its one-off events until told they were written (as the delivery
    file does since F6)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.pending: list[tuple[str, str, str, str]] = []
        self.written: list[list[str]] = []

    def alert_events(self) -> list:
        return list(self.pending)

    def alert_events_written(self, keys: list[str]) -> None:
        self.written.append(list(keys))
        self.pending = [e for e in self.pending if e[0] not in keys]


class Crash(BaseException):
    """The process dying (nothing catches it)."""


def test_only_the_delivery_source_has_the_services_delivery_hooks():
    """The delivery reviewer's condition 3 (reply_5): the service's step 9
    (``RuntimeService._raise_source_conditions``) raises, re-sends and SWEEPS the alerts under
    ``SOURCE_CONDITION_PREFIX`` for any source that defines ``alert_conditions``, notifies once
    whatever ``alert_events`` hands out, and acknowledges them through ``alert_events_written``.
    Those steps were reviewed for the collector's delivery file alone, so no other source class
    may define any of the three: otherwise an operator session (``OperatorLineSource``, which main
    added after the round-3 search; its own notices go through ``take_notices``), a live session
    or an X session would run delivery steps nobody reviewed. Checked by name on every source
    class, and by a search of every class of the package, so a new one is caught too."""
    import ast

    from tradingbot.runtime.operator_lines import OperatorLineSource
    from tradingbot.runtime.sources import DeliveryFileSource

    hooks = ("alert_conditions", "alert_events", "alert_events_written")
    for cls in (OperatorLineSource, ReplayFileSource, XTimelineSource):
        assert [h for h in hooks if hasattr(cls, h)] == [], cls.__name__
    assert all(callable(getattr(DeliveryFileSource, h)) for h in hooks)
    package = Path(__file__).resolve().parents[1] / "src" / "tradingbot"
    defined = set()
    for path in package.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
            defined |= {(path.relative_to(package).as_posix(), cls.name, fn.name)
                        for fn in cls.body
                        if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef)
                        and fn.name in hooks}
    assert defined == {("runtime/sources.py", "DeliveryFileSource", h) for h in hooks}


def test_the_sources_conditions_and_the_operators_never_read_alerts_never_sweep_each_other(
        tmp_path):
    """Beside the operator writer's alert (its 83b8df5, merged here): PAPER_OPERATOR_LINES_NEVER_READ
    is raised and swept under ``OPERATOR_NEVER_READ_PREFIX`` by the operator's own step; the
    source's own conditions are raised and swept under ``SOURCE_CONDITION_PREFIX`` by step 9 (the
    collector's delivery file only). The alerts store sweeps by ``LIKE prefix%`` (where ``_``
    matches any one character): neither prefix matches the other's keys, so neither step can
    resolve the other's alert."""
    rt = Runtime(tmp_path, [post("9101", 0, ENTRY)])
    now, alerter = rt.clock.now(), rt.service.alerter
    source_key = S.SOURCE_CONDITION_PREFIX + "COLLECTOR_STOPPED"
    operator_key = S.OPERATOR_NEVER_READ_PREFIX + "0123456789abcdef"
    assert not source_key.startswith(S.OPERATOR_NEVER_READ_PREFIX)
    assert not operator_key.startswith(S.SOURCE_CONDITION_PREFIX)
    for first, second in ((S.SOURCE_CONDITION_PREFIX, operator_key),
                          (S.OPERATOR_NEVER_READ_PREFIX, source_key)):
        alerter.raise_(source_key, "DELIVERY_COLLECTOR_STOPPED", "Collector stopped", "m", now)
        alerter.raise_(operator_key, "PAPER_OPERATOR_LINES_NEVER_READ", "Never read", "m", now)
        swept = alerter.sweep(first, set(), now)
        assert swept == [source_key if first == S.SOURCE_CONDITION_PREFIX else operator_key]
        assert [a["key"] for a in rt.store.alerts(open_only=True)] == [second]
        alerter.sweep(second, set(), now)
    rt.service.close()


def test_one_off_events_are_forgotten_only_after_the_alerter_wrote_them(tmp_path, monkeypatch):
    """F6 (the review of 6c6dcdf, section 1b): the service tells the source which events it may
    forget only after ``Alerter.event`` has written every one of them; a failure in between (the
    process dies) leaves them with the source, which hands them out again at the next cycle."""
    rt = Runtime(tmp_path, [post("9101", 0, ENTRY)])
    src = KeepingSource(rt.config.source.file, rt.store, clock=rt.clock.now, compression=1.0)
    rt.restart(source=src)
    src.pending = [("TEST:A", "TEST_EVENT", "One", "first"), ("TEST:B", "TEST_EVENT", "Two", "second")]
    real, calls = rt.service.alerter.event, []

    def dies_at_the_second(key, *args, **kwargs):
        calls.append(key)
        if len(calls) == 2:
            raise Crash
        return real(key, *args, **kwargs)

    monkeypatch.setattr(rt.service.alerter, "event", dies_at_the_second)
    with pytest.raises(Crash):
        rt.run(1)
    assert src.written == [] and len(src.pending) == 2  # nothing forgotten
    monkeypatch.setattr(rt.service.alerter, "event", real)
    rt.run(1)
    assert src.written == [["TEST:A", "TEST:B"]] and src.pending == []
    rt.run(2)
    assert src.written == [["TEST:A", "TEST:B"]]  # told again only while not yet written
    assert [t for k, t, _ in rt.notifier.sent if k == "TEST_EVENT"] == ["One", "One", "Two"]


def test_a_one_off_event_no_channel_accepted_is_delivered_at_a_later_cycle(tmp_path):
    rt = Runtime(tmp_path, [post("9101", 0, ENTRY)])

    class Refusing(type(rt.notifier)):
        refuse = True

        def notify(self, kind, title, message):
            if kind == "TEST_EVENT" and self.refuse:
                return False  # no channel accepted it
            return super().notify(kind, title, message)

    rt.notifier = Refusing()
    src = TellingSource(rt.config.source.file, rt.store, clock=rt.clock.now, compression=1.0)
    rt.restart(source=src)
    src.pending.append(("TEST:DONE:1", "TEST_EVENT", "A one-off fact", "what happened, once"))
    rt.run(1)
    assert "TEST_EVENT" not in rt.notifier.kinds()
    assert [a["notified"] for a in rt.store.open_alerts_under("EVENT:SOURCE_CONDITION:")] == [
        0]  # kept open and un-notified, not lost
    rt.notifier.refuse = False
    rt.run(2)
    assert rt.notifier.kinds().count("TEST_EVENT") == 1
    assert rt.store.open_alerts_under("EVENT:SOURCE_CONDITION:") == []


def _mock_lifecycle(folder, monkeypatch, *, hook: bool) -> dict:
    """Mock mode on the posts format: an entry, a stop move, an unverified close (blocked: a
    refused exit, alerted), the close, then the HALT (alerted)."""
    if not hook:  # the service as it was before the line
        monkeypatch.setattr(S.RuntimeService, "_raise_source_conditions", lambda self, now: None)
    posts = [post("9101", 0, ENTRY), post("9102", 30, RAISE_STOP),
             post("9103", 60, CLOSE, verified=False), post("9104", 90, CLOSE)]
    folder.mkdir()
    rt = Runtime(folder, posts)
    try:
        rt.run(40)
        rt.halt()
        rt.run(3)
        result = {"sent": list(rt.notifier.sent),
                  "alerts": [(a["key"], a["kind"], a["detail"], a["opened_at"], a["resolved_at"],
                              a["notified"]) for a in rt.store.alerts()],
                  "signals": [{k: v for k, v in s.items() if k != "seq"} for s in rt.signals()],
                  "actions": [{k: v for k, v in a.items() if k != "seq"} for a in rt.actions()],
                  "events": [(e["event"], e["detail"]) for e in rt.store.events()
                             if e["event"] != "SERVICE_START"]}
        # the run's own folder (the halt file's path) is the one thing that differs by design
        return json.loads(json.dumps(result).replace(str(folder), "<the run's folder>"))
    finally:
        rt.service.close()
        monkeypatch.undo()


def test_mock_mode_on_the_posts_format_is_the_same_with_the_line(tmp_path, monkeypatch):
    before = _mock_lifecycle(tmp_path / "before", monkeypatch, hook=False)
    after = _mock_lifecycle(tmp_path / "after", monkeypatch, hook=True)
    assert any(a[0].startswith("EXIT_REFUSED:") for a in after["alerts"])  # alerts were raised
    assert any(a[0] == "HALT" for a in after["alerts"])
    assert after == before
    assert not any(a[0].startswith(S.SOURCE_CONDITION_PREFIX) for a in after["alerts"])


def test_paper_mode_on_the_posts_format_is_the_same_with_the_line(tmp_path, monkeypatch):
    """Paper mode reading the owner's own replay file (``format = "posts"``) on the fake SDK
    session: the same notifications and alerts (kinds, titles, keys) with the line as without."""
    pytest.importorskip("ibapi")
    from r2p_harness import CLOSE_TEXT, ENTRY_TEXT, PaperRun

    def lifecycle(folder, hook: bool) -> dict:
        if not hook:
            monkeypatch.setattr(S.RuntimeService, "_raise_source_conditions",
                                lambda self, now: None)
        try:
            with PaperRun(folder) as run:
                assert type(run.service.source) is ReplayFileSource
                run.cycle()
                run.advance(1)
                run.post(ENTRY_TEXT)
                run.cycle()
                run.cycles(2)
                run.post(CLOSE_TEXT)
                run.cycle()
                run.cycles(2)
                return {"sent": [(k, t) for k, t, _ in run.notifier.sent],
                        "alerts": [(a["key"], a["kind"], a["resolved_at"] is None)
                                   for a in run.service.store.alerts()],
                        "decisions": [(d["action"], d["status"], d["reasons"])
                                      for d in run.decisions()],
                        "frames": len(run.frames()), "ledger": run.ledger()}
        finally:
            monkeypatch.undo()

    before = lifecycle(tmp_path / "before", hook=False)
    after = lifecycle(tmp_path / "after", hook=True)
    assert [d[:2] for d in after["decisions"]] == [("OPEN", "EXECUTED"), ("CLOSE", "EXECUTED")]
    assert after == before
    assert not any(a[0].startswith(S.SOURCE_CONDITION_PREFIX) for a in after["alerts"])


# ================================================================== the order config's state directory (C5)


def invented_order_config(root: Path, state: Path) -> Path:
    """An INVENTED private order config naming paper-runtime-1 (no real account), its state
    directory ``state`` (created 0700, as the order module requires)."""
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(state, 0o700)
    p = root / "paper_orders.toml"
    p.write_text("\n".join([
        'mode = "paper"', 'host = "127.0.0.1"', "port = 7497", "client_id = 7",
        'account = "DU9990001"', 'tws_profile_ini = "/Users/someone/Jts/jts.ini"',
        'tws_os_user = "someone"', 'read_only_check = "config-read"',
        'orders = "paper-runtime-1"', f'state_dir = "{state}"']) + "\n")
    os.chmod(p, 0o600)
    return p


def _paper_config(tmp_path: Path, *, delivery: bool, order_state: str):
    from dlv_handoff import Handoff, event_line
    from test_r2p_locks import PAPER_MAPPING, _raw

    from tradingbot.runtime.config import parse_config

    handoff = Handoff(tmp_path / "collector")
    handoff.append(event_line("START_POINT", at="x", mode="WINDOW_START", since_id_set=False))
    raw = _raw(tmp_path, "paper", PAPER_MAPPING,
               **({"source": handoff.source_table()} if delivery else {}))
    folder = handoff.folder if delivery else Path(raw["source"]["file"]).parent
    state = folder / "orders-state" if order_state == "in the source's folder" \
        else tmp_path / "orders-state"
    invented_order_config(tmp_path, state)  # the path _raw names
    return parse_config(raw, base=tmp_path), folder


def test_an_order_state_directory_in_the_delivery_files_folder_is_refused_before_any_session(
        tmp_path, monkeypatch):
    from tradingbot.runtime import app as A
    from tradingbot.runtime import paper as P
    from tradingbot.runtime.config import DELIVERY_WRITE_PATH_REFUSED, ConfigError

    config, _ = _paper_config(tmp_path, delivery=True, order_state="in the source's folder")
    checks, sessions = [], []
    monkeypatch.setattr(P, "build_problem", lambda cfg: checks.append(cfg) or None)
    with pytest.raises(ConfigError, match=f"paper mode: {DELIVERY_WRITE_PATH_REFUSED}: the order "
                                          "config's state_dir lies in the folder"):
        A.build_service(config, session_factory=lambda cfg: sessions.append(cfg))
    assert checks == [] and sessions == []  # before the build record and any session


@pytest.mark.parametrize(("delivery", "order_state", "named"), [
    (True, "in the source's folder", True), (True, "elsewhere", True),
    (False, "in the source's folder", False), (False, "elsewhere", False)])
def test_only_the_delivery_format_names_a_folder_to_the_order_assembly(tmp_path, monkeypatch,
                                                                        delivery, order_state,
                                                                        named):
    """INERT for the posts format: the assembly passes ``refuse_inside=None``, so the order
    config's state directory is accepted wherever it was before (even beside the replay file)."""
    from tradingbot.runtime import app as A
    from tradingbot.runtime import paper as P
    from tradingbot.runtime.config import ConfigError

    config, folder = _paper_config(tmp_path, delivery=delivery, order_state=order_state)
    passed = []

    def spy(order_config, **kw):
        passed.append(kw.get("refuse_inside"))
        raise P.PaperStartRefused("STOPPED BY THE TEST")

    monkeypatch.setattr(P, "build_broker", spy)
    with pytest.raises(ConfigError, match="STOPPED BY THE TEST"):
        A.build_service(config)
    assert passed == [folder if named else None]


# ================================================================== the rehearsal mark (N3)


def _delivery_raw(tmp_path: Path, **source) -> dict:
    from dlv_handoff import Handoff, event_line
    from test_r2p_locks import PAPER_MAPPING, _raw

    handoff = Handoff(tmp_path / "collector")
    handoff.append(event_line("START_POINT", at="x", mode="WINDOW_START", since_id_set=False))
    return _raw(tmp_path, "paper", PAPER_MAPPING, source={**handoff.source_table(), **source})


def _posts_raw(tmp_path: Path, mode: str) -> dict:
    """A valid config of ``mode`` on the posts format (the owner's own replay file)."""
    if mode == "paper":
        from test_r2p_locks import PAPER_MAPPING, _raw
        return _raw(tmp_path, "paper", PAPER_MAPPING)
    from test_ibkr_paper_disabled_by_default import _runtime_raw
    return _runtime_raw(tmp_path, mode)


def test_the_rehearsal_mark_is_false_by_default_and_a_real_boolean(tmp_path):
    from tradingbot.runtime.config import ConfigError, parse_config

    assert parse_config(_delivery_raw(tmp_path), base=tmp_path).source.rehearsal is False
    for value in (True, False):
        config = parse_config(_delivery_raw(tmp_path, rehearsal=value), base=tmp_path)
        assert config.source.rehearsal is value
    for value in ("true", 1, "yes"):  # only TOML's own true or false
        with pytest.raises(ConfigError, match="source.replay.rehearsal"):
            parse_config(_delivery_raw(tmp_path, rehearsal=value), base=tmp_path)


@pytest.mark.parametrize("mode", ["mock", "shadow", "paper"])
@pytest.mark.parametrize("value", [True, False])
def test_the_rehearsal_mark_is_refused_for_every_other_format(tmp_path, mode, value):
    """INERT for every other format: a config that names the key is refused (it was refused as
    an unknown key before the line, whatever its value); one that does not name it parses into
    the same model as before, ``rehearsal`` false and read by nothing."""
    from tradingbot.runtime.config import ConfigError, parse_config

    raw = _posts_raw(tmp_path, mode)
    assert raw["source"].get("format", "posts") == "posts"
    assert parse_config(raw, base=tmp_path).source.rehearsal is False
    with pytest.raises(ConfigError, match="rehearsal is a key of the sp500_delivery format only"):
        parse_config({**raw, "source": {**raw["source"], "rehearsal": value}}, base=tmp_path)


def test_the_session_inputs_name_the_mark_for_the_delivery_format_only(tmp_path):
    """INERT for the posts format: its session inputs are the same five keys as before the line
    (also pinned by ``test_r2p_replay_file.py::test_the_session_inputs_are_recorded_at_start``);
    with the delivery file, a sixth says whether the session is a rehearsal."""
    from tradingbot.runtime import paper as P
    from tradingbot.runtime.config import parse_config

    def inputs(config) -> dict:
        return P.session_inputs(config, lexicon_sha256=None, replay_sha256="r")

    before = {"experiment": P.EXPERIMENT_NAME, "runtime_config_sha256": None,
              "lexicon_sha256": None, "replay_file_sha256": "r", "mapping_sha256": P.MAPPING_SHA256}
    posts = parse_config(_posts_raw(tmp_path, "paper"), base=tmp_path)
    assert posts.source.format == "posts" and inputs(posts) == before
    for value in (False, True):
        delivery = parse_config(_delivery_raw(tmp_path, rehearsal=value), base=tmp_path)
        assert inputs(delivery) == {**before, "delivery_rehearsal": value,
                                    "delivery_notify_channels": ["log", "alerts_file"]}
    assert inputs(parse_config(_delivery_raw(tmp_path), base=tmp_path))[
        "delivery_rehearsal"] is False


@pytest.mark.parametrize(("notify", "names"), [
    ({}, ["log", "alerts_file"]), ({"macos": True}, ["log", "alerts_file", "macos"]),
    ({"channels": ["log", "macos"]}, ["log", "macos"]),
    ({"channels": ["alerts_file", "macos"], "macos": True}, ["alerts_file", "macos"])])
def test_the_delivery_sessions_inputs_name_its_notification_channels(tmp_path, notify, names):
    """F3 (the review of 6c6dcdf, section 3): with the delivery file as the source, the session
    inputs (journaled, and printed at start) name the channels the alerts go to, exactly those
    ``runtime.app.build_notifier`` builds from the same config; the posts format's inputs carry
    nothing new (the test above and test_r2p_replay_file's exact pin)."""
    from tradingbot.runtime import app as A
    from tradingbot.runtime import notify as N
    from tradingbot.runtime import paper as P
    from tradingbot.runtime.config import parse_config

    raw = {**_delivery_raw(tmp_path), "notify": notify}
    config = parse_config(raw, base=tmp_path)
    got = P.session_inputs(config, lexicon_sha256=None, replay_sha256="r")
    assert got["delivery_notify_channels"] == names
    built = [type(c) for c in A.build_notifier(config).notifiers]
    kinds = {"log": N.LogFileNotifier, "alerts_file": N.AlertsFileNotifier,
             "macos": N.MacOSNotifier}
    assert built == [kinds[n] for n in names]
    posts = parse_config({**_posts_raw(tmp_path, "paper"), "notify": notify}, base=tmp_path)
    assert "delivery_notify_channels" not in P.session_inputs(posts, lexicon_sha256=None,
                                                              replay_sha256="r")


def test_the_start_message_says_when_the_session_is_a_rehearsal():
    """``scripts/run_service.py``: the paper start message is the one line as before for any
    session not marked a rehearsal, and a second, loud line for one that is."""
    import runpy

    script = Path(__file__).resolve().parents[1] / "scripts" / "run_service.py"
    banner = runpy.run_path(str(script), run_name="not_main")["paper_banner"]
    plain = {"experiment": "paper-runtime-1", "mapping_sha256": "m", "replay_file_sha256": "r"}
    assert banner(plain) == ["paper session inputs (SHA-256): " + json.dumps(plain,
                                                                            sort_keys=True)]
    assert banner({**plain, "delivery_rehearsal": False}) == [
        "paper session inputs (SHA-256): " + json.dumps({**plain, "delivery_rehearsal": False},
                                                        sort_keys=True)]
    lines = banner({**plain, "delivery_rehearsal": True})
    assert len(lines) == 2 and '"delivery_rehearsal": true' in lines[0]
    assert lines[1].startswith("REHEARSAL: ") and "TEST MODE" in lines[1]
    # F3: the delivery format's channels, beside the rehearsal line
    lines = banner({**plain, "delivery_rehearsal": False,
                    "delivery_notify_channels": ["log", "alerts_file"]})
    assert lines[1:] == [("NOTIFICATION CHANNELS: log, alerts_file (none of them shows on "
                          "the screen: [notify] macos = true adds the macOS banner)")]
    lines = banner({**plain, "delivery_rehearsal": False,
                    "delivery_notify_channels": ["log", "alerts_file", "macos"]})
    assert lines[1:] == ["NOTIFICATION CHANNELS: log, alerts_file, macos"]


def _run_service_module():
    """``scripts/run_service.py`` as a module (its ``main()`` and the names it looks up)."""
    import importlib.util

    path = Path(__file__).resolve().parents[1] / "scripts" / "run_service.py"
    spec = importlib.util.spec_from_file_location("run_service_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_main_prints_the_experiments_banner_and_the_delivery_inputs_for_a_delivery_session(
        tmp_path, monkeypatch, capsys):
    """Both reviewers (the delivery reviewer's reply_5, section 1; the runtime reviewer's
    reply_11, section 2): git merged ``main()`` by itself, each side having changed one call site.
    For a delivery session it prints BOTH the session inputs with the delivery keys and the
    notification channels (the delivery side's ``paper_banner``) and the experiment's running
    banner (main's ``running_banner``), in that order. The service is a stand-in carrying the
    session inputs ``runtime.paper.session_inputs`` gives the parsed delivery config; nothing
    connects."""
    from types import SimpleNamespace

    from tradingbot.runtime import paper as P
    from tradingbot.runtime.config import parse_config

    config = parse_config(_delivery_raw(tmp_path), base=tmp_path)
    inputs = P.session_inputs(config, lexicon_sha256=None, replay_sha256="r" * 64)
    ran = []
    service = SimpleNamespace(
        paper_inputs=inputs, close=lambda: ran.append("closed"),
        broker=SimpleNamespace(experiment=SimpleNamespace(name="paper-runtime-1")),
        run_forever=lambda stop: ran.append(stop()))
    script = _run_service_module()
    monkeypatch.setattr(script, "load_config", lambda path: config)
    monkeypatch.setattr(script, "build_service", lambda cfg, **kwargs: service)
    assert script.main(["--config", str(tmp_path / "runtime.toml")]) == 0
    channels = ", ".join(inputs["delivery_notify_channels"])
    assert capsys.readouterr().out.splitlines() == [
        "paper session inputs (SHA-256): " + json.dumps(inputs, sort_keys=True),
        (f"NOTIFICATION CHANNELS: {channels} (none of them shows on the screen: [notify] macos = "
         "true adds the macOS banner)"),
        ("service running (paper mode: ORDERS on the paper account of experiment "
         f"paper-runtime-1); heartbeat at {config.heartbeat_file}")]
    assert inputs["delivery_rehearsal"] is False and ran == [False, "closed"]


def test_an_unreadable_order_config_is_refused_plainly_not_with_a_traceback(tmp_path,
                                                                           monkeypatch, capsys):
    """The runtime reviewer's reply_11, section 1, and the delivery reviewer's reply_5, section 2:
    the order config's loader raises the read-only adapter's ``ConfigError``, not the runtime's,
    and with the delivery format it is now the first error a config can meet (B1 reads the order
    config first). ``main()`` refuses it like every config error: "refusing to start", exit 2
    (before: an unhandled traceback, exit 1). Nothing is built: no state directory."""
    from tradingbot.runtime.config import parse_config

    config = parse_config(_delivery_raw(tmp_path), base=tmp_path)
    order_config = invented_order_config(tmp_path, tmp_path / "orders-state")  # the path _raw names
    os.chmod(order_config, 0o644)  # readable by others: the loader refuses it
    script = _run_service_module()
    monkeypatch.setattr(script, "load_config", lambda path: config)
    assert script.main(["--config", str(tmp_path / "runtime.toml")]) == 2
    err = capsys.readouterr().err
    assert err.startswith("refusing to start: ") and "Traceback" not in err
    assert not config.paths.state_dir.exists()


def test_the_order_assembly_refuses_only_when_told_the_folder(tmp_path, monkeypatch):
    """``build_broker`` itself: with no folder named (every other source) an order state
    directory anywhere goes on to the build record exactly as before; with the delivery file's
    folder named, one in it is refused first."""
    pytest.importorskip("ibapi")  # build_broker loads the order session's module after the check
    from tradingbot.runtime import paper as P
    from tradingbot.runtime.config import DELIVERY_WRITE_PATH_REFUSED

    folder = tmp_path / "private"
    folder.mkdir(mode=0o700)
    order_config = invented_order_config(tmp_path, folder / "orders-state")
    monkeypatch.setattr(P, "build_problem", lambda cfg: "STOPPED BY THE TEST")
    sessions = []
    with pytest.raises(P.PaperStartRefused, match="BUILD REFUSED: STOPPED BY THE TEST"):
        P.build_broker(order_config, state_dir=tmp_path / "state",
                       session_factory=lambda cfg: sessions.append(cfg))
    with pytest.raises(P.PaperStartRefused, match=DELIVERY_WRITE_PATH_REFUSED):
        P.build_broker(order_config, state_dir=tmp_path / "state",
                       session_factory=lambda cfg: sessions.append(cfg), refuse_inside=folder)
    assert sessions == []
