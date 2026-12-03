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


# ================================================================== a delivered repost (C1)


def test_a_delivered_repost_is_never_an_order(tmp_path):
    """The review of 1a02580, F1 and C1: a repost the collector marks as such is never the
    publisher's instruction. An opening's text delivered as a repost while flat sends nothing; the
    same text delivered as his own post opens the one share; a close's text delivered as a repost
    sends nothing and the share stays held and protected."""
    handoff, run = delivery_run(tmp_path)
    with run:
        run.cycle()
        run.advance(1)
        reposted_entry = deliver(run, handoff, ENTRY_TEXT, n=1, repost=True)
        run.cycle()
        run.cycles(2)
        (sig,) = signals(run, reposted_entry["post_id"])
        assert sig["duplicate"] == 0
        rows = decided(run, reposted_entry["post_id"])
        assert rows and all(r["status"] == "NO_TRADE" for r in rows), rows
        assert all("REPOST_NOT_AUTHOR_INSTRUCTION" in r["reasons"] for r in rows), rows
        assert run.frames() == [] and run.submissions() == 0 and run.ledger() == []
        own = deliver(run, handoff, ENTRY_TEXT, n=2)
        run.cycle()
        run.cycles(2)
        assert [(d["action"], d["status"]) for d in decided(run, own["post_id"])] == [
            ("OPEN", "EXECUTED")], run.explain()
        frames = run.frames()
        assert len(frames) == 3 and run.protection() == ["CONFIRMED"]
        run.advance(5)
        reposted_close = deliver(run, handoff, CLOSE_TEXT, n=3, repost=True)
        run.cycle()
        run.cycles(2)
        rows = decided(run, reposted_close["post_id"])
        assert rows and all(r["status"] == "NO_TRADE" for r in rows), rows
        assert run.frames() == frames and run.submissions() == 3
        assert run.ledger() == [1] and run.broker_position() == 1
        assert run.protection() == ["CONFIRMED"]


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


# ================================================================== a close crashed and redelivered (C7)


class RuntimeCrash(BaseException):
    """The runtime process dying (nothing catches it)."""


@pytest.mark.parametrize("collector_writes_it_again", [False, True])
def test_a_delivered_close_crashed_and_redelivered_sends_no_additional_sell(
        tmp_path, collector_writes_it_again):
    """C7 (the review of 1a02580, section 2: the crash tested was the opening's, never the
    close's): a publisher close is delivered, decided and executed (one SELL, both exits
    cancelled, flat); the runtime dies after its journal and before its cursor moves past the
    close; restarted, it is handed the close again (and the collector may write it again). The
    redelivery is a duplicate row with no gateway pass: zero additional SELL orders, frames or
    submissions, still flat and reconciled."""
    handoff, run = delivery_run(tmp_path)
    handoff.append(event_line("START", at="2026-12-16T14:59:00Z", test=False))
    with run:
        opened(run, handoff)
        run.advance(5)
        now = run.clock()
        close = post_line(snowflake(now - timedelta(seconds=1), 3), now - timedelta(seconds=1),
                          now, text=CLOSE_TEXT)
        handoff.append(close)
        source = run.service.source
        commit = source.commit

        def crash_at_commit(post):
            if post.post_id == close["post_id"]:
                raise RuntimeCrash
            return commit(post)

        source.commit = crash_at_commit
        run.delivered()
        with pytest.raises(RuntimeCrash):
            run.cycle()
        (first,) = signals(run, close["post_id"])
        assert first["duplicate"] == 0
        assert [(d["action"], d["status"]) for d in decided(run, close["post_id"])] == [
            ("CLOSE", "EXECUTED")], run.explain()
        sells = [f for f in run.frames() if f["action"] == "SELL"]
        frames, submissions = run.frames(), run.submissions()
        journal = list(run.session._counter.entries)
        assert len(sells) == 3  # the two index exits and the close's own SELL
        if collector_writes_it_again:
            handoff.append(close)
        run.restart()
        assert run.service.source.cursor() == "3"  # before the close: handed it again
        run.delivered()
        run.cycle()
        run.cycles(3)
        rows = signals(run, close["post_id"])
        assert [s["duplicate"] for s in rows] == [0, 1]
        dup = run.service.store.signal_actions(rows[1]["seq"])
        assert [(a["action"], a["gate_decided_at"]) for a in dup if a["action"] == "CLOSE"] == [
            ("CLOSE", None)]  # recorded, never decided again
        assert [f for f in run.frames() if f["action"] == "SELL"] == sells  # zero additional
        assert run.frames() == frames and run.submissions() == submissions
        assert list(run.session._counter.entries) == journal
        assert run.ledger() == [0] and run.broker_position() == 0
        rec = run.service.last_reconciliation
        assert rec is not None and rec.clean
        assert run.service.source.cursor() == "4"  # a second copy is never a post: no commit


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


# ================================================================== a file replaced mid-session (C2)


def test_a_delivery_file_replaced_mid_session_stops_the_source_and_alerts_at_once(tmp_path):
    """C2 through the paper runtime: the delivery file is replaced by another one (the same path,
    still private) that holds a close. The cycle that meets it reads nothing, alerts the owner in
    plain words at once (not after the source's failure threshold) and keeps alerting on the usual
    schedule only; the share stays held with its exits."""
    from dlv_handoff import canonical

    from tradingbot.runtime.service import SOURCE_CONDITION_PREFIX
    from tradingbot.runtime.sources import DELIVERY_SOURCE_STOPPED

    handoff, run = delivery_run(tmp_path)
    with run:
        opened(run, handoff)
        frames = run.frames()
        run.advance(5)
        now = run.clock()
        close = post_line(snowflake(now - timedelta(seconds=1), 9), now - timedelta(seconds=1),
                          now, text=CLOSE_TEXT)
        data = b"".join(canonical(x) + b"\n" for x in [
            event_line("START_POINT", at="x", mode="WINDOW_START", since_id_set=False), close])
        fd = os.open(handoff.path, os.O_WRONLY | os.O_TRUNC)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        run.delivered()
        run.cycle()
        told = [(t, m) for k, t, m in run.notifier.sent if k == DELIVERY_SOURCE_STOPPED]
        assert len(told) == 1, run.notifier.sent
        title, message = told[0]
        assert title == "Delivery file: the runtime stopped reading posts"
        assert str(handoff.path) in message and "shortened, rotated or replaced" in message
        assert CLOSE_TEXT not in message and ENTRY_TEXT not in message
        assert signals(run, close["post_id"]) == []  # nothing of the replacement was read
        assert run.service.health["source"].consecutive_failures == 1
        run.cycles(3)
        assert len([k for k, _, _ in run.notifier.sent if k == DELIVERY_SOURCE_STOPPED]) == 1
        keys = {a["key"] for a in run.service.store.open_alerts_under(SOURCE_CONDITION_PREFIX)}
        assert "SOURCE_CONDITION:DELIVERY:STOPPED" in keys
        assert signals(run, close["post_id"]) == [] and run.frames() == frames
        assert run.ledger() == [1] and run.broker_position() == 1
        assert run.protection() == ["CONFIRMED"]


# ================================================================== a bad line (C4)


def test_a_close_followed_by_a_bad_line_is_acted_on_then_the_source_stops_and_says_so(tmp_path):
    """C4 through the paper runtime (the review's case: before, a publisher close followed by a
    bad line was never read until the file was repaired, by then stale): the close is decided and
    executed, then the source stops at the bad line and the owner is told in plain words in the
    same cycle; the next cycles read nothing and do not alert again before the usual schedule."""
    from tradingbot.runtime.sources import DELIVERY_SOURCE_STOPPED

    handoff, run = delivery_run(tmp_path)
    handoff.append(event_line("START", at="2026-12-16T14:59:00Z", test=False))
    with run:
        opened(run, handoff)
        run.advance(5)
        now = run.clock()
        close = post_line(snowflake(now - timedelta(seconds=1), 3), now - timedelta(seconds=1),
                          now, text=CLOSE_TEXT)
        later = post_line(snowflake(now, 4), now, now, text=ENTRY_TEXT)
        handoff.append(close)
        handoff.append_raw(b'{"kind": "POST",\n')  # line 5
        handoff.append(later)
        run.delivered()
        run.cycle()
        assert [(d["action"], d["status"]) for d in decided(run, close["post_id"])] == [
            ("CLOSE", "EXECUTED")], run.explain()
        told = [m for k, _, m in run.notifier.sent if k == DELIVERY_SOURCE_STOPPED]
        assert len(told) == 1
        assert f"Line 5 of the delivery file {handoff.path} is not a valid delivery line " \
               "(NOT_JSON)" in told[0]
        assert CLOSE_TEXT not in told[0] and ENTRY_TEXT not in told[0]
        run.cycles(3)
        assert run.ledger() == [0] and run.broker_position() == 0
        assert signals(run, later["post_id"]) == []  # nothing after the bad line
        assert run.service.health["source"].consecutive_failures >= 1
        assert len([k for k, _, _ in run.notifier.sent if k == DELIVERY_SOURCE_STOPPED]) == 1


# ================================================================== a re-dated post (C6)


def test_a_late_post_re_dated_as_fresh_is_never_acted_on(tmp_path):
    """C6 through the paper runtime (the review's F3): an opening whose post id was created 95 s
    ago but whose line says it was published a second ago (a collector defect writing its receipt
    time as the publication) would pass the 90-second rule as fresh. Its times disagree with its
    id's own: the source stops at it, nothing is decided or sent, the owner is told at once."""
    import re

    from tradingbot.runtime.sources import DELIVERY_SOURCE_STOPPED

    handoff, run = delivery_run(tmp_path)
    handoff.append(event_line("START", at="2026-12-16T14:59:00Z", test=False))
    with run:
        run.cycle()
        run.advance(120)  # well past the first start
        run.cycle()
        now = run.clock()
        line = post_line(snowflake(now - timedelta(seconds=95), 1), now - timedelta(seconds=1),
                         now, text=ENTRY_TEXT)
        handoff.append(line)
        run.delivered()
        run.cycle()
        run.cycles(2)
        assert signals(run, line["post_id"]) == [] and run.frames() == []
        assert run.submissions() == 0 and run.ledger() == []
        (told,) = [m for k, _, m in run.notifier.sent if k == DELIVERY_SOURCE_STOPPED]
        assert re.search(r"\(ID_TIME_MISMATCH:post_id:-94\.\d{3}s\)", told), told
        assert "cannot be trusted for the 90-second rule" in told and ENTRY_TEXT not in told


# ================================================================== the collector's own lines (C3)


def test_a_stopped_collector_is_alerted_at_once_and_its_lines_journaled(tmp_path):
    """C3 through the paper runtime: the collector's STOP line is alerted in plain words in the
    cycle that reads it (a stopped collector is not "no posts"), re-alerted only on the usual
    schedule, resolved by its next START; every event line is journaled once."""
    from tradingbot.runtime.service import SOURCE_CONDITION_PREFIX
    from tradingbot.runtime.sources import DELIVERY_COLLECTOR_EVENT, DELIVERY_COLLECTOR_STOPPED

    handoff, run = delivery_run(tmp_path)
    handoff.append(event_line("START", at="2026-12-16T14:59:00Z", test=False))
    with run:
        opened(run, handoff)

        def told() -> list[str]:
            return [m for k, _, m in run.notifier.sent if k == DELIVERY_COLLECTOR_STOPPED]

        assert told() == []
        handoff.append(event_line("STOP", at="2026-12-16T15:00:30Z", code="STOPPED_BY_OWNER"))
        run.cycle()
        (message,) = told()
        assert "stopped delivering at 2026-12-16T15:00:30Z (code STOPPED_BY_OWNER" in message
        assert str(handoff.path) in message and ENTRY_TEXT not in message
        run.cycles(3)
        assert len(told()) == 1
        (alert,) = run.service.store.open_alerts_under(SOURCE_CONDITION_PREFIX)
        assert alert["key"] == "SOURCE_CONDITION:DELIVERY:COLLECTOR_STOPPED"
        assert run.service.health["source"].consecutive_failures == 0  # still read, not failing
        handoff.append(event_line("START", at="2026-12-16T15:01:00Z", test=False))
        run.cycle()
        assert run.service.store.open_alerts_under(SOURCE_CONDITION_PREFIX) == []
        journaled = [(e["detail"]["line"], e["detail"]["kind"]) for e in run.service.store.events()
                     if e["event"] == DELIVERY_COLLECTOR_EVENT]
        assert journaled == [(1, "START_POINT"), (2, "START"), (4, "STOP"), (5, "START")]
        assert run.ledger() == [1] and run.protection() == ["CONFIRMED"]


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
