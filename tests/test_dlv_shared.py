"""THE SHARED LINES of the delivery path's before-session items (the review of 1a02580, C1 to C8),
each inert for every other source, format and mode: the same alerts, notifications and journal
with the line as without it. Invented posts only; no socket, no private folder.

``RuntimeService._raise_source_conditions``: a source that names conditions of its own
(``alert_conditions``; only the collector's delivery file does) has them alerted in plain words;
for every other source nothing is raised or resolved.

``paper.build_broker(..., refuse_inside=...)`` (C5): with the delivery format only, the order
config's state directory may not lie in the delivery file's folder; refused as soon as that
config is read, before the build record and any session. Every other source passes None."""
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
        assert not hasattr(cls, "alert_conditions")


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
