"""N6 (the review of d68dd24): THE DELIVERY ALERT KINDS REACH THE OWNER through the real channel
classes, SDK-free. The runtime service (mock mode on the simulated broker; the delivery source is
mode-free and its alerts are step 9 of ``_raise_alerts`` in every mode) follows an invented
delivery file through every state that raises a delivery kind; its notifier is the real one, built
from the config by ``runtime.app.build_notifier`` (``notify.build_channels``): the notifications
log, the alerts file the dashboard reads, and the macOS notification centre, whose ``osascript``
call is the one thing recorded instead of run. No network, no real post, nothing else stubbed.

There is no severity and no filter by kind in this build: every channel the config names receives
every kind (``FanoutNotifier``). What reaches the owner's screen is decided by ``[notify]`` alone:
the default channels are the two local files (seen in the dashboard's Exceptions page or by reading
them), and a pushed notification needs ``macos = true`` (or ``"macos"`` in ``channels``)."""
from __future__ import annotations

import json
import os
import sys
from datetime import timedelta
from pathlib import Path

from dlv_handoff import AUTHOR, Handoff, event_line, post_line, snowflake
from runtime_harness import Runtime

from tradingbot.runtime import app as A
from tradingbot.runtime import notify as N
from tradingbot.runtime.config import NotifyConfig
from tradingbot.runtime.sources import (
    DELIVERY_COLLECTOR_GAP,
    DELIVERY_COLLECTOR_STOPPED,
    DELIVERY_COLLECTOR_TEST_MODE,
    DELIVERY_SOURCE_RESUMED,
    DELIVERY_SOURCE_STOPPED,
    DeliveryFileSource,
)
from tradingbot.runtime.store import RuntimeStore

TEXT = "INVENTED: a remark with no instruction in it."  # never in any notification
KINDS = (DELIVERY_COLLECTOR_STOPPED, DELIVERY_COLLECTOR_GAP, DELIVERY_COLLECTOR_TEST_MODE,
         DELIVERY_SOURCE_STOPPED, DELIVERY_SOURCE_RESUMED)


def rewrite(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_TRUNC)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def test_the_default_channels_are_the_two_local_files_and_push_nothing():
    """What the owner's private config must say for a delivery alert to appear on his screen: the
    defaults write the notifications log and the alerts file only."""
    default = NotifyConfig()
    assert (default.channels, default.macos) == (["log", "alerts_file"], False)
    assert set(N.NOTIFIER_FACTORIES) >= {"log", "alerts_file", "macos"}


def test_every_delivery_kind_reaches_every_configured_channel(tmp_path, monkeypatch):
    shown = []  # the macOS notification centre's calls, recorded instead of run
    monkeypatch.setattr(N.subprocess, "run", lambda args, **kw: shown.append(args))
    rt = Runtime(tmp_path, notify={"channels": ["log", "alerts_file", "macos"]})
    rt.notifier = A.build_notifier(rt.config, rt.clock.now)  # the real channels, from the config
    channels = {type(c) for c in rt.notifier.notifiers}
    assert channels == {N.LogFileNotifier, N.AlertsFileNotifier, N.MacOSNotifier}
    for c in rt.notifier.notifiers:
        if isinstance(c, N.MacOSNotifier) and sys.platform != "darwin":
            c.enabled = True  # the class as on the owner's Mac; only its call is recorded
    handoff = Handoff(tmp_path / "collector")
    handoff.append(event_line("START_POINT", at="x", mode="WINDOW_START", since_id_set=False))
    src = DeliveryFileSource(handoff.path, RuntimeStore(rt.config.runtime_db), clock=rt.clock.now,
                             expected_author_id=AUTHOR)
    rt.restart(source=src)

    def deliver(n: int) -> None:
        now = rt.clock.now()
        handoff.append(post_line(snowflake(now - timedelta(seconds=1), n),
                                 now - timedelta(seconds=1), now, text=TEXT))

    def cycles(n: int = 1) -> None:
        for _ in range(n):
            rt.step(5.0)

    cycles()  # no START: the collector is not delivering
    handoff.append(event_line("START", at="2026-06-01T14:00:10Z", test=False),
                   event_line("GAP", code="RATE_LIMITED", at="2026-06-01T14:00:20Z",
                              retry_after=60, **{"from": "2026-06-01T14:00:10Z"}))
    deliver(1)
    cycles()  # its reads failing
    kept = handoff.path.read_bytes()
    rewrite(handoff.path, b"")
    cycles()  # shortened: the source stops
    rewrite(handoff.path, kept)
    cycles(8)  # put back: reading resumes, once past the source's backoff
    handoff.append(event_line("STOP", at="2026-06-01T14:01:00Z", code="STOPPED_BY_OWNER"),
                   event_line("START", at="2026-06-01T14:01:05Z", test=True))
    deliver(2)
    cycles(8)  # in test mode: its post stops the source (N3), once past the backoff

    logged = [json.loads(x) for x in rt.config.notification_log.read_text().splitlines()]
    filed = [json.loads(x) for x in rt.config.alerts_file.read_text().splitlines()]
    dashboard = N.read_alerts_file(rt.config.alerts_file)  # the Exceptions page's reader
    for kind in KINDS:
        in_log = [x for x in logged if x["kind"] == kind]
        in_file = [x for x in filed if x["kind"] == kind]
        on_screen = [a for a in shown if f"subtitle \"{kind}\"" in a[2]]
        assert in_log and in_file and on_screen, (kind, [x["kind"] for x in logged])
        assert in_log == in_file  # the same lines in both files
        assert any(x["kind"] == kind for x in dashboard)
        for x in in_log:  # the banner's title is the alert's own plain title
            assert x["title"] and f'with title "TradingBot: {x["title"]}"' in "".join(
                a[2] for a in on_screen)
    assert [a[:2] for a in shown] == [["osascript", "-e"]] * len(shown)
    assert len(logged) == len(shown)  # every notification reached all three channels
    every = json.dumps(logged) + json.dumps(filed) + json.dumps(shown)
    assert TEXT not in every  # never a post's text
    stops = [x["message"] for x in logged if x["kind"] == DELIVERY_SOURCE_STOPPED]
    assert any("FILE_SHRUNK" in m for m in stops) and any("TEST MODE" in m for m in stops)
    resumed = [x["message"] for x in logged if x["kind"] == DELIVERY_SOURCE_RESUMED]
    assert len(resumed) == 1 and "may be decided late" in resumed[0]


def test_the_macos_banner_shows_the_title_and_kind_and_the_first_240_characters(monkeypatch):
    """What the pushed banner carries (the class as it is, its call recorded): the title, the kind
    and the message's first 240 characters. A delivery message is longer (it names the file's
    path): the banner's title says what happened; the whole text is in the log, the alerts file
    and the dashboard."""
    shown = []
    mac = N.MacOSNotifier(runner=lambda args, **kw: shown.append(args), platform="darwin")
    message = "x" * 300
    mac.notify(DELIVERY_SOURCE_STOPPED, "Delivery file: the runtime stopped reading posts",
               message)
    ((_, _, script),) = shown
    assert f'display notification "{"x" * 240}" with title "TradingBot: Delivery file: the ' \
           f'runtime stopped reading posts" subtitle "{DELIVERY_SOURCE_STOPPED}"' == script
