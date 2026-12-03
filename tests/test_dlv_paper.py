"""THE COLLECTOR'S HANDOFF through the paper runtime (DECIDED 76, 78), offline, on the FAKE SDK
session (``tests/r2p_harness.py``, the runtime's own assembly in mode "paper"). Requires the real
``ibapi``. INVENTED delivery lines in the collector's own shape (``tests/dlv_handoff.py``); the
collector itself is driven in ``tests/dlv_proof.py``. No socket, no private folder.

Every post of the delivery source is LIVE (``LIVE_API_USER_CONTEXT``): the runtime decides it at
its own clock, and the 90-second rule and the opening's send deadline count from the post's
PUBLICATION, never from the collector's receipt."""
from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path

import pytest

pytest.importorskip("ibapi")

from dlv_handoff import Handoff, event_line, inside, opened_paths, post_line, snowflake
from r2p_harness import CLOSE_TEXT, ENTRY_TEXT, PaperRun

from tradingbot.runtime import app as A
from tradingbot.runtime.sources import DeliveryFileSource


def delivery_run(tmp_path: Path) -> tuple[Handoff, PaperRun]:
    handoff = Handoff(tmp_path / "collector")
    handoff.append(event_line("START_POINT", at="x", mode="WINDOW_START", since_id_set=False))
    return handoff, PaperRun(tmp_path / "runtime", source=handoff.source_table())


def deliver(run: PaperRun, handoff: Handoff, text: str, *, age: float = 1.0,
            receipt_age: float = 0.0, n: int = 1, **kw) -> dict:
    """The collector's line of a post published ``age`` s ago and received ``receipt_age`` s
    ago; the next cycle decides it."""
    now = run.clock()
    published = now - timedelta(seconds=age)
    line = post_line(kw.pop("post_id", None) or snowflake(published, n), published,
                     now - timedelta(seconds=receipt_age), text=text, **kw)
    handoff.append(line)
    run.delivered()
    return line


def signals(run: PaperRun, post_id: str) -> list[dict]:
    return [s for s in run.service.store.signals() if s["post_id"] == post_id]


def decided(run: PaperRun, post_id: str) -> list[dict]:
    return [{"status": a["status"], "reasons": a["reasons"], "action": a["action"]}
            for s in signals(run, post_id) for a in run.service.store.signal_actions(s["seq"])]


def opened(run: PaperRun, handoff: Handoff) -> dict:
    run.cycle()
    run.advance(1)
    line = deliver(run, handoff, ENTRY_TEXT)
    run.cycle()
    run.cycles(2)
    assert [(d["action"], d["status"]) for d in decided(run, line["post_id"])] == [
        ("OPEN", "EXECUTED")], run.explain()
    assert len(run.frames()) == 3 and run.protection() == ["CONFIRMED"]
    return line


# ================================================================== an edit


def test_an_edit_delivered_is_held_for_review_and_sends_nothing(tmp_path):
    handoff, run = delivery_run(tmp_path)
    with run:
        original = opened(run, handoff)
        run.advance(5)
        now = run.clock()
        edit = post_line(snowflake(now, 2), handoff_time(original, "published_at"),
                         now, text=ENTRY_TEXT.replace("Target", "First target"), revision=2,
                         source_id=original["post_id"], revised=now - timedelta(seconds=1))
        handoff.append(edit)
        run.delivered()
        run.cycle()
        run.cycles(2)
        (sig,) = signals(run, edit["post_id"])
        assert (sig["revision"], sig["source_id"]) == (2, original["post_id"])
        assert sig["published_at"] == handoff_time(original, "published_at").isoformat()
        rows = decided(run, edit["post_id"])
        assert rows and all(r["status"] == "HOLD" and "SOURCE_EDIT_REQUIRES_REVIEW" in r["reasons"]
                            for r in rows), rows
        assert len(run.frames()) == 3 and run.submissions() == 3 and run.ledger() == [1]
        assert run.protection() == ["CONFIRMED"]


def handoff_time(line: dict, key: str):
    from datetime import datetime
    return datetime.fromisoformat(line[key])


# ================================================================== the provenance lock


def test_the_provenance_lock_never_refuses_a_delivered_post(tmp_path):
    """Paper mode refuses, journals and alerts any line not written live (the reviewed
    correction's provenance lock, ``RuntimeService._handle``). Every post of the delivery source is
    LIVE, whatever its line carries, so the lock refuses none of them: an edit, an unverified post
    and a cut-off post, each line naming another provenance, all reach the gateway, which holds or
    blocks each on its own rule, and nothing is sent."""
    from tradingbot.runtime import notify as N
    from tradingbot.runtime import paper as P

    handoff, run = delivery_run(tmp_path)
    with run:
        original = opened(run, handoff)
        run.advance(5)
        now = run.clock()
        published = handoff_time(original, "published_at")
        edit = post_line(snowflake(now, 2), published, now, text=ENTRY_TEXT, revision=2,
                         source_id=original["post_id"], revised=now - timedelta(seconds=1))
        unverified = post_line(snowflake(now, 3), now - timedelta(seconds=1), now,
                               text=ENTRY_TEXT, verified=False)
        cut = post_line(snowflake(now, 4), now - timedelta(seconds=1), now, text=ENTRY_TEXT,
                        complete=False)
        lines = [{**edit, "provenance": "MANUAL"},
                 {**unverified, "provenance": "ARCHIVE_API_USER_CONTEXT"},
                 {**cut, "provenance": "SYNTHETIC"}]
        handoff.append(*lines)
        run.delivered()
        run.cycle()
        run.cycles(2)
        assert [e for e in run.service.store.events() if e["event"] == P.LINE_NOT_LIVE] == []
        assert [k for k, _, _ in run.notifier.sent if k == N.PAPER_REPLAY_LINE_NOT_LIVE] == []
        for line, reason in ((edit, "SOURCE_EDIT_REQUIRES_REVIEW"),
                             (unverified, "SOURCE_NOT_AUTHENTICATED"),
                             (cut, "SOURCE_TEXT_TRUNCATED")):
            (sig,) = signals(run, line["post_id"])
            assert sig["provenance"] == "LIVE_API_USER_CONTEXT"
            rows = decided(run, line["post_id"])
            assert rows and all(r["status"] in ("HOLD", "BLOCK") and reason in r["reasons"]
                                for r in rows), rows
        assert len(run.frames()) == 3 and run.submissions() == 3 and run.ledger() == [1]


# ================================================================== a version delivered twice


@pytest.mark.parametrize("restarted", [None, "the collector", "the runtime", "both"])
def test_a_version_delivered_twice_makes_no_second_signal_and_no_order(tmp_path, restarted):
    handoff, run = delivery_run(tmp_path)
    with run:
        line = opened(run, handoff)
        frames, journal = run.frames(), list(run.session._counter.entries)
        if restarted in ("the collector", "both"):
            handoff.append(event_line("STOP", at="a", code="STOPPED_BY_OWNER"),
                           event_line("START", at="b", test=False))
        handoff.append(line)  # the same version, delivered again
        if restarted in ("the runtime", "both"):
            run.restart()
        run.cycles(3)
        assert len(signals(run, line["post_id"])) == 1  # not even a duplicate row
        assert run.frames() == frames and list(run.session._counter.entries) == journal
        assert run.ledger() == [1] and run.protection() == ["CONFIRMED"]


# ================================================================== lateness from publication


def test_lateness_is_measured_from_publication_not_from_the_collectors_receipt(tmp_path):
    handoff, run = delivery_run(tmp_path)
    with run:
        run.cycle()
        run.advance(120)  # well past the first start (an older post is never acted on)
        run.cycle()
        # published 91 s ago, received by the collector a second ago: stale by publication
        line = deliver(run, handoff, ENTRY_TEXT, age=91, receipt_age=1)
        run.cycle()
        (sig,) = signals(run, line["post_id"])
        assert sig["provenance"] == "LIVE_API_USER_CONTEXT"
        assert sig["received_at"] != sig["published_at"]
        rows = decided(run, line["post_id"])
        assert [(r["action"], r["status"]) for r in rows] == [("OPEN", "BLOCK")], rows
        assert "SOURCE_STALE_OR_FUTURE" in rows[0]["reasons"]
        assert run.frames() == [] and run.submissions() == 0


def test_a_late_close_delivered_is_retained_and_not_acted_on(tmp_path):
    handoff, run = delivery_run(tmp_path)
    with run:
        opened(run, handoff)
        run.advance(120)  # published after the first start, 95 s before it is delivered
        line = deliver(run, handoff, CLOSE_TEXT, age=95, receipt_age=1, n=3)
        run.cycle()
        run.cycles(2)
        rows = decided(run, line["post_id"])
        assert [(r["action"], r["status"]) for r in rows] == [("CLOSE", "BLOCK")], rows
        assert "SOURCE_STALE_OR_FUTURE" in rows[0]["reasons"]
        assert len(run.frames()) == 3 and run.ledger() == [1]


def test_the_opening_send_deadline_counts_from_publication(tmp_path):
    """Published 88 s before the decision, received a second before it: the opening's deadline is
    the publication plus 90 s (2 s after the decision), the earliest of its three terms; counted
    from the receipt it would be 89 s later. The wall clock stands still across the deciding
    cycle (``_clock.pause``), so the machine's load decides nothing."""
    import _clock

    handoff, run = delivery_run(tmp_path)
    with run:
        run.cycle()
        run.advance(120)
        run.cycle()
        deadlines = []
        original = run.broker.entry_deadline

        def spy():
            deadlines.append(original())
            return deadlines[-1]

        run.broker.entry_deadline = spy
        _clock.pause()
        try:
            line = deliver(run, handoff, ENTRY_TEXT, age=88, receipt_age=1)
            run.cycle()
        finally:
            _clock.resume()
        published = handoff_time(line, "published_at")
        assert run.broker._published_at == published
        assert deadlines, run.explain()
        when, why = deadlines[0]
        assert why == "the post's publication + its signal-age limit"
        assert when == published + timedelta(seconds=90)
        assert [(r["action"], r["status"]) for r in decided(run, line["post_id"])] == [
            ("OPEN", "EXECUTED")], run.explain()


def test_a_post_older_than_the_first_start_is_journaled_and_never_acted_on(tmp_path):
    """The delivery file holds the whole record window: a post published before the runtime's
    first start is consumed and journaled by identity, never decided."""
    handoff = Handoff(tmp_path / "collector")
    from r2p_harness import START
    early = START - timedelta(minutes=10)
    line = post_line(snowflake(early), early, early + timedelta(seconds=3), text=ENTRY_TEXT)
    handoff.append(line)
    with PaperRun(tmp_path / "runtime", source=handoff.source_table()) as run:
        run.cycles(2)
        events = [e["detail"] for e in run.service.store.events()
                  if e["event"] == "POST_BEFORE_FIRST_START"]
        assert [e["post_id"] for e in events] == [line["post_id"]]
        assert signals(run, line["post_id"]) == [] and run.frames() == []
        assert run.service.source.cursor() == "1"


# ================================================================== the owner-only rule


def test_the_delivery_file_opened_to_others_mid_session_is_not_read(tmp_path):
    handoff, run = delivery_run(tmp_path)
    with run:
        run.cycle()
        run.advance(1)
        os.chmod(handoff.path, 0o644)
        line = deliver(run, handoff, ENTRY_TEXT)
        run.cycle()
        assert signals(run, line["post_id"]) == [] and run.frames() == []
        assert run.service.health["source"].consecutive_failures >= 1
        os.chmod(handoff.path, 0o600)
        for _ in range(30):  # past the source's backoff after the failure
            if run.service.health["source"].due(run.clock()):
                break
            run.advance(1)
        run.delivered()
        run.cycle()
        assert [(d["action"], d["status"]) for d in decided(run, line["post_id"])] == [
            ("OPEN", "EXECUTED")], run.explain()


# ================================================================== independence and one reader


def test_the_runtime_never_opens_the_sealed_review_or_anything_but_the_delivery_file(tmp_path):
    """The whole paper runtime (its assembly, cycles with a decision, a restart, its close) opens
    nothing in the S&P 500 private root but the delivery file, and that only to read it; the
    owner's record and the collector's files beside it are untouched."""
    handoff = Handoff(tmp_path / "collector")
    handoff.append(event_line("START_POINT", at="x", mode="WINDOW_START", since_id_set=False))
    before = handoff.review_files()
    with opened_paths() as seen, PaperRun(tmp_path / "runtime",
                                          source=handoff.source_table()) as run:
        opened(run, handoff)
        run.restart()
        run.cycles(2)
    root = inside(seen, handoff.folder)
    assert root and {path for _, path, _ in root} == {os.path.realpath(handoff.path)}
    assert all(event == "open" and not writes for event, _, writes in root), root
    assert handoff.digests() == before


def test_only_the_collector_reads_the_timeline(tmp_path, monkeypatch):
    built, called = [], []
    monkeypatch.setattr(A, "XTimelineSource", lambda **kw: built.append(kw))
    monkeypatch.setattr(A.UrllibTransport, "__call__",
                        lambda self, *a, **k: called.append(a) or pytest.fail("a request"))
    handoff, run = delivery_run(tmp_path)
    with run:
        assert type(run.service.source) is DeliveryFileSource
        opened(run, handoff)
        run.cycles(2)
    assert built == [] and called == []
