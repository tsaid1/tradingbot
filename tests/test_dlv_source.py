"""THE COLLECTOR'S HANDOFF as paper mode's source (DECIDED 76, 78), SDK-free: every rule of
``runtime.sources.DeliveryFileSource`` and of its config, on INVENTED delivery lines written exactly
as the S&P 500 collector writes them (``tests/dlv_handoff.py``; the shape pinned against the
collector's own code when its folder is here). No socket, no private folder, invented data only.
The same rules through the paper runtime on the fake SDK session: ``tests/test_dlv_paper.py``."""
from __future__ import annotations

import ast
import json
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from dlv_handoff import (
    AUTHOR,
    Handoff,
    canonical,
    event_line,
    inside,
    opened_paths,
    post_line,
    snowflake,
)
from dlv_proof import NOT_NAMED, find_tools
from pydantic import ValidationError
from test_r2p_locks import PAPER_MAPPING, _raw

from tradingbot.runtime import app as A
from tradingbot.runtime.config import (
    DELIVERY_FORMAT,
    PAPER_COMPRESSION_REFUSED,
    ConfigError,
    ReplaySourceConfig,
    parse_config,
)
from tradingbot.runtime.sources import (
    DELIVERY_AUTHOR_NOT_VERIFIED,
    DELIVERY_COLLECTOR_EVENT,
    DELIVERY_COLLECTOR_GAP,
    DELIVERY_COLLECTOR_STOPPED,
    DELIVERY_COLLECTOR_TEST_MODE,
    DELIVERY_EVENT_KINDS,
    DELIVERY_MAX_LINE_BYTES,
    DELIVERY_SOURCE_RESUMED,
    DELIVERY_SOURCE_STOPPED,
    DeliveryFileSource,
    ReplayFileSource,
    SourceError,
)
from tradingbot.runtime.store import RuntimeStore
from tradingbot.source_events import Provenance
from tradingbot.validator import gate_source

T = datetime(2026, 12, 9, 15, 0, 1, tzinfo=UTC)
ENTRY = "INVENTED: long the index here. Stop below. Target above."  # never interpreted here
EDIT = "INVENTED: the same post, edited."


def entry(n: int = 1, *, published=T, received=None, **kw) -> dict:
    return post_line(snowflake(published, n), published, received or published
                     + timedelta(seconds=2), text=ENTRY, **kw)


def source(tmp_path: Path, handoff: Handoff, store: RuntimeStore | None = None, *,
           rehearsal: bool = False):
    store = store or RuntimeStore(tmp_path / "state" / "runtime.sqlite3")
    return DeliveryFileSource(handoff.path, store, expected_author_id=AUTHOR,
                              rehearsal=rehearsal), store


def take(src) -> list:
    """One poll, every post committed in order (as the service does after processing each)."""
    posts = src.poll()
    for p in posts:
        src.commit(p)
    return posts


def told(src) -> list:
    """The source's one-off notices, then the acknowledgement that they were written (as the
    service does after ``Alerter.event``, F6): the next call hands out only newer ones."""
    events = src.alert_events()
    src.alert_events_written([key for key, *_ in events])
    return events


@pytest.fixture
def handoff(tmp_path) -> Handoff:
    (tmp_path / "state").mkdir()
    h = Handoff(tmp_path / "collector")
    h.append(event_line("START_POINT", at="2026-12-09T14:59:00.000000Z", mode="WINDOW_START",
                        since_id_set=False))
    return h


# ================================================================== the line travels unchanged


def test_a_delivered_version_reaches_the_runtime_with_its_ids_and_times_unchanged(tmp_path,
                                                                                   handoff):
    line = entry()
    handoff.append(line)
    src, _ = source(tmp_path, handoff)
    (p,) = src.poll()
    assert (p.post_id, p.source_id, p.revision) == (line["post_id"], line["source_id"], 1)
    assert p.published_at == T and p.revised_at is None
    assert p.received_at == T + timedelta(seconds=2)  # the collector's receipt, kept apart
    assert p.received_at != p.published_at
    assert p.provenance is Provenance.LIVE_API_USER_CONTEXT and p.is_live
    assert p.available_at == p.received_at  # a live post becomes available at its receipt
    assert p.verified_author and p.author_id == AUTHOR and p.text_complete
    assert p.text == ENTRY and src.realtime and src.name == "sp500_delivery"
    assert isinstance(src, ReplayFileSource)  # paper mode's lock: a replay-file source


@pytest.mark.parametrize("carried", [None, "MANUAL", "SYNTHETIC", "ARCHIVE_API_USER_CONTEXT",
                                     "LIVE_API_USER_CONTEXT"])
def test_every_post_the_source_yields_is_live_whatever_a_line_carries(tmp_path, handoff,
                                                                      carried):
    """Paper mode acts only on live lines (the owner's decision after the review of the
    connection): the delivery source can produce no post with another provenance. A line of the
    collector carries none; a line that names one anyway (not the collector's shape) still gives
    a LIVE post, judged by the 90-second rule from its publication, never replayed as history."""
    lines = [entry(1), entry(2, verified=False), entry(3, complete=False),
             post_line(snowflake(T + timedelta(seconds=48), 4), T, T + timedelta(seconds=50),
                       text=EDIT, revision=2, source_id=snowflake(T, 1),
                       revised=T + timedelta(seconds=48))]  # the edit's id carries its own time
    if carried is not None:
        lines = [{**x, "provenance": carried} for x in lines]
    handoff.append(*lines)
    src, _ = source(tmp_path, handoff)
    posts = take(src)
    assert len(posts) == 4
    assert {p.provenance for p in posts} == {Provenance.LIVE_API_USER_CONTEXT}
    assert all(p.is_live and p.available_at == p.received_at for p in posts)


def test_an_unverified_or_cut_off_post_reaches_the_gateway_as_such(tmp_path, handoff):
    handoff.append(entry(1, verified=False), entry(2, complete=False))
    src, _ = source(tmp_path, handoff)
    unverified, cut = src.poll()
    assert not unverified.verified_author and unverified.author_id == DELIVERY_AUTHOR_NOT_VERIFIED
    assert gate_source(unverified.to_replay_source(), T).reasons == ["SOURCE_NOT_AUTHENTICATED"]
    assert not cut.text_complete
    assert gate_source(cut.to_replay_source(), T).reasons == ["SOURCE_TEXT_TRUNCATED"]


def test_an_edit_is_its_own_entry_with_the_original_publication_and_is_held(tmp_path, handoff):
    """The collector writes an edit as a new version: a new post id, the root as source id,
    revision 2, the ORIGINAL publication and its own edit time. The product holds it."""
    original = entry()
    edited_at = T + timedelta(seconds=40)
    edit = post_line(snowflake(edited_at, 2), T, edited_at + timedelta(seconds=2), text=EDIT,
                     revision=2, source_id=original["post_id"], revised=edited_at)
    handoff.append(original, edit)
    src, _ = source(tmp_path, handoff)
    first, second = src.poll()
    assert second.post_id == edit["post_id"] != first.post_id
    assert second.source_id == first.source_id and second.revision == 2
    assert second.published_at == first.published_at == T  # lateness counts from here
    assert second.revised_at == edited_at
    decision = gate_source(second.to_replay_source(), edited_at + timedelta(seconds=3))
    assert (decision.status, decision.reasons) == ("HOLD", ["SOURCE_EDIT_REQUIRES_REVIEW"])


# ================================================================== the collector's three checks (C1)


def test_a_delivered_repost_reaches_the_gateway_as_a_repost(tmp_path, handoff):
    """The review of 1a02580, F1: the repost flag travels as the collector wrote it, and the
    gateway never trades a repost (it is not the publisher's own instruction)."""
    handoff.append(entry(1, repost=True), entry(2))
    src, _ = source(tmp_path, handoff)
    repost, original = take(src)
    assert repost.is_repost and not original.is_repost
    assert repost.verified_author and repost.text_complete  # only the one flag differs
    decision = gate_source(repost.to_replay_source(), T)
    assert (decision.status, decision.reasons) == ("NO_TRADE", ["REPOST_NOT_AUTHOR_INSTRUCTION"])
    assert gate_source(original.to_replay_source(), T) is None


@pytest.mark.parametrize("flag", ["author_verified", "text_complete", "is_repost"])
@pytest.mark.parametrize("value", [1, 0, "true", "false", None, "missing"])
def test_a_check_that_is_not_a_real_boolean_stops_the_source(tmp_path, handoff, flag, value):
    """C1: each of the collector's three checks must be JSON true or false. A 1 or a "true"
    could otherwise read as a repost that is "not a repost" (fail open); the line stops the
    source, naming the field only (never a value of the line)."""
    bad = entry(2, published=T + timedelta(seconds=9))
    if value == "missing":
        del bad[flag]
    else:
        bad[flag] = value
    handoff.append(entry(1), bad)
    src, _ = source(tmp_path, handoff)
    assert len(take(src)) == 1  # the valid post before it (C4)
    with pytest.raises(SourceError, match=rf"stopped: NOT_A_BOOLEAN:{flag} at line 3"):
        src.poll()
    (_, _, message), = (c for k, c in src.alert_conditions().items() if k == "DELIVERY:STOPPED")
    assert f"Line 3, code NOT_A_BOOLEAN:{flag}: not a valid delivery line." in message


# ================================================================== the post id's own time (C6)


def redated(n: int, *, id_at, published, revision: int = 1, source_at=None, revised=None) -> dict:
    """A POST line whose ids carry ``id_at`` (and ``source_at``) whatever its times say."""
    line = post_line(snowflake(id_at, n), published, (revised or published)
                     + timedelta(seconds=2), text=ENTRY, revision=revision, revised=revised,
                     source_id=snowflake(source_at, 50 + n) if source_at else None)
    return line


@pytest.mark.parametrize(("offset", "taken"), [(0.0, True), (1.999, True), (-1.999, True),
                                               (2.001, False), (-2.001, False)])
def test_a_publication_time_within_the_tolerance_of_the_ids_own_is_taken(tmp_path, handoff,
                                                                         offset, taken):
    """C6: a first revision's post id carries its publication (X's created_at is that time cut
    to the second); within 2 s it is taken, beyond it the source stops at the line."""
    good = entry(1)
    line = redated(2, id_at=T + timedelta(seconds=10),
                   published=T + timedelta(seconds=10 + offset))
    handoff.append(good, line)
    src, _ = source(tmp_path, handoff)
    posts = take(src)
    if taken:
        assert [p.post_id for p in posts] == [good["post_id"], line["post_id"]]
        assert src.alert_conditions().get("DELIVERY:STOPPED") is None
        return
    assert [p.post_id for p in posts] == [good["post_id"]]
    import re
    with pytest.raises(SourceError,
                       match=re.escape(f"ID_TIME_MISMATCH:post_id:{-offset:+.3f}s at line 3")):
        src.poll()


@pytest.mark.parametrize("defect", ["the receipt time written as the publication",
                                    "an edit's time written as its publication",
                                    "an edit's own time not its id's",
                                    "an edit without its edit time",
                                    "a post id that is not an X id"])
def test_a_line_whose_times_disagree_with_its_ids_stops_the_source(tmp_path, handoff, defect):
    """The review's F3: nothing checked ``published_at``; a collector defect writing the receipt
    or the edit time there would turn a late post into a fresh one. The line stops the source
    (the posts before it are read), named in plain words with the measured difference."""
    original = T
    if defect == "the receipt time written as the publication":
        line, code = redated(2, id_at=original, published=original + timedelta(seconds=95)), \
            "ID_TIME_MISMATCH:post_id:-95.000s"
    elif defect == "an edit's time written as its publication":
        edited = original + timedelta(seconds=40)
        line, code = redated(2, id_at=edited, published=edited, revision=2, source_at=original,
                             revised=edited), "ID_TIME_MISMATCH:source_id:-40.000s"
    elif defect == "an edit's own time not its id's":
        line, code = redated(2, id_at=original, published=original, revision=2,
                             source_at=original, revised=original + timedelta(seconds=40)), \
            "ID_TIME_MISMATCH:post_id:-40.000s"
    elif defect == "an edit without its edit time":
        line = redated(2, id_at=original, published=original, revision=2, source_at=original)
        line["revised_at"] = None
        code = "EDIT_WITHOUT_REVISED_AT"
    else:
        line, code = {**entry(2), "post_id": "post-two"}, "ID_NOT_A_SNOWFLAKE:post_id"
    good = entry(1)
    handoff.append(good, line)
    src, _ = source(tmp_path, handoff)
    assert [p.post_id for p in take(src)] == [good["post_id"]]
    with pytest.raises(SourceError, match=f"stopped: {code} at line 3 "):
        src.poll()
    ((_, _, message),) = (c for k, c in src.alert_conditions().items() if k == "DELIVERY:STOPPED")
    assert f"Line 3, code {code}: not a valid delivery line." in message
    assert ("cannot be trusted for the 90-second rule" in message) == code.startswith(
        "ID_TIME_MISMATCH")
    assert_plain_words(message, handoff)


def test_an_honest_edit_is_taken(tmp_path, handoff):
    """The collector's own shape of an edit: the root's id carries the publication, the edit's
    id its edit time (within X's cut to the second)."""
    edited = T + timedelta(seconds=40, milliseconds=730)
    line = redated(2, id_at=edited, published=T, revision=2, source_at=T,
                   revised=edited.replace(microsecond=0))
    handoff.append(line)
    src, _ = source(tmp_path, handoff)
    (p,) = take(src)
    assert (p.revision, p.published_at, p.revised_at) == (2, T, edited.replace(microsecond=0))


# ================================================================== a version delivered twice


def test_a_version_on_two_lines_is_passed_on_once_in_one_run(tmp_path, handoff):
    line = entry()
    handoff.append(line, line)
    src, _ = source(tmp_path, handoff)
    assert [p.post_id for p in take(src)] == [line["post_id"]]
    assert take(src) == []
    handoff.append(line)  # a third time, later in the same run
    assert take(src) == []


@pytest.mark.parametrize("restarted", ["the collector", "the runtime", "both"])
def test_a_version_delivered_again_across_a_restart_is_never_passed_on(tmp_path, handoff,
                                                                        restarted):
    line, later = entry(1), entry(2, published=T + timedelta(seconds=30))
    handoff.append(line)
    src, store = source(tmp_path, handoff)
    assert [p.post_id for p in take(src)] == [line["post_id"]]
    if restarted in ("the collector", "both"):  # its STOP and START lines, then the version again
        handoff.append(event_line("STOP", at="x", code="STOPPED_BY_OWNER"),
                       event_line("START", at="y", test=False))
    handoff.append(line)
    if restarted in ("the runtime", "both"):
        src, _ = source(tmp_path, handoff, store)  # a new process on the same state
    handoff.append(later)
    assert [p.post_id for p in take(src)] == [later["post_id"]]
    assert take(src) == []


def test_a_version_received_again_with_another_receipt_time_is_passed_on_once(tmp_path,
                                                                              handoff):
    """The same version received again (a later receipt time, the collector's ``window`` or
    ``tool_version`` aside): the same post, skipped as before."""
    line = entry()
    handoff.append(line, {**line, "received_at": "2026-12-09T15:05:00.000000Z", "window": "OUT",
                          "tool_version": "sp500-follow/2"})
    src, store = source(tmp_path, handoff)
    assert [p.post_id for p in take(src)] == [line["post_id"]]
    assert take(src) == [] and stopped(src, store) == ([], [])


@pytest.mark.parametrize("change", ["text", "published_at", "author_verified", "is_repost",
                                    "text_complete", "links"])
def test_a_second_line_with_the_same_id_but_other_content_stops_the_source(tmp_path, handoff,
                                                                           change):
    """(d) of the review of 1a02580, reply 3: a second line with the same post id but other
    content was skipped silently. The collector writes each version once, so two contents under
    one id mean one of them is not what X served: the source stops at the later line, named in
    plain words (both lines, never a value of either); the posts before it are read."""
    from tradingbot.runtime.sources import DELIVERY_SAME_ID_OTHER_CONTENT

    line, later = entry(1), entry(3, published=T + timedelta(seconds=30))
    other = dict(line)
    if change == "text":
        other["text"] = EDIT
    elif change == "published_at":  # still within the id's own time (C6 passes it)
        other["published_at"] = "2026-12-09T15:00:01.500000Z"
    elif change == "links":
        other["links"] = [{"relation": "quoted", "post_id": "1"}]
    else:
        other[change] = not line[change]
    between = entry(2, published=T + timedelta(seconds=10))
    handoff.append(line, between, other, later)
    src, store = source(tmp_path, handoff)
    assert [p.post_id for p in take(src)] == [line["post_id"], between["post_id"]]
    with pytest.raises(SourceError, match=f"stopped: {DELIVERY_SAME_ID_OTHER_CONTENT} at line 4 "):
        src.poll()
    (_, _, message) = src.alert_conditions()["DELIVERY:STOPPED"]
    assert f"Line 4, code {DELIVERY_SAME_ID_OTHER_CONTENT}: it carries the post id of line 2 " \
           "with other content" in message
    assert "Line 2 was read as the post" in message
    assert_plain_words(message, handoff)
    assert line["post_id"] not in message
    assert stopped(src, store)[1] == [(DELIVERY_SOURCE_STOPPED, {
        "file": str(handoff.path), "code": DELIVERY_SAME_ID_OTHER_CONTENT, "line": 4})]


def test_a_version_handed_out_but_not_committed_is_handed_again_once_after_a_restart(tmp_path,
                                                                                      handoff):
    """The runtime crashed after its decision, before its cursor moved: the next process is handed
    the version again (the service's once-only ledger journals it as a duplicate, no order:
    ``tests/dlv_proof.py`` step 5); a second line of it is still never passed on."""
    line = entry()
    handoff.append(line)
    src, store = source(tmp_path, handoff)
    assert [p.post_id for p in src.poll()] == [line["post_id"]]  # not committed
    handoff.append(line)
    src, _ = source(tmp_path, handoff, store)
    assert [p.post_id for p in take(src)] == [line["post_id"]]
    assert take(src) == []


# ================================================================== a file shortened, rotated or replaced (C2)


def rewrite(handoff: Handoff, data: bytes) -> None:
    """Someone else rewrites the delivery file in place (it stays the user's own, 0600)."""
    fd = os.open(handoff.path, os.O_WRONLY | os.O_TRUNC)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def stopped(src, store) -> tuple[list, list]:
    """The source's stop condition (if named) and its journaled stops and resumptions."""
    events = [(e["event"], e["detail"]) for e in store.events()
              if e["event"] in (DELIVERY_SOURCE_STOPPED, DELIVERY_SOURCE_RESUMED)]
    return [c for c in src.alert_conditions().items() if c[0] == "DELIVERY:STOPPED"], events


def assert_plain_words(message: str, handoff: Handoff, *texts: str) -> None:
    """A sentence the owner can act on: the file, what the runtime did, what to do; no post
    text."""
    assert str(handoff.path) in message
    assert "stopped following the file" in message and "unchanged" in message
    for text in (ENTRY, EDIT, *texts):
        assert text not in message


@pytest.mark.parametrize("how", ["shortened", "rotated", "replaced, the same length",
                                 "replaced, longer"])
def test_a_file_shortened_rotated_or_replaced_stops_the_source_and_says_so(tmp_path, handoff,
                                                                           how):
    """The review of 1a02580, F4 and C2: the source keeps the bytes it consumed (their length and
    SHA-256) in its own state; a file that no longer begins with them is detected before anything
    is read. Before, a shorter file yielded nothing forever with no error, and a longer
    replacement's earlier lines were skipped silently and its later ones taken."""
    one, two = entry(1), entry(2, published=T + timedelta(seconds=5))
    handoff.append(one, two)
    src, store = source(tmp_path, handoff)
    assert len(take(src)) == 2 and src.cursor() == "3"
    original = handoff.path.read_bytes()
    later = entry(3, published=T + timedelta(seconds=9))
    if how == "shortened":
        rewrite(handoff, original[:-10])
        code = "FILE_SHRUNK"
    elif how == "rotated":  # moved aside; the collector starts a new file with a new post
        os.rename(handoff.path, handoff.folder / "delivery.jsonl.1")
        Handoff(handoff.folder.parent).append(later)
        code = "FILE_SHRUNK"
    elif how == "replaced, the same length":  # one digit of a consumed post id changed
        i = original.index(two["post_id"].encode()) + 3
        rewrite(handoff, original[:i] + (b"1" if original[i:i + 1] != b"1" else b"2")
                + original[i + 1:])
        code = "FILE_REWRITTEN"
    else:  # another history, longer than what was consumed, then a new post
        other = [entry(n, published=T + timedelta(seconds=n)) for n in (5, 6, 7)]
        rewrite(handoff, b"".join(canonical(x) + b"\n" for x in [*other, later]))
        code = "FILE_REWRITTEN"
    for _ in range(3):
        with pytest.raises(SourceError, match=f"delivery file stopped: {code} at line 3"):
            src.poll()
    assert src.cursor() == "3"  # nothing consumed
    conditions, events = stopped(src, store)
    ((key, (kind, title, message)),) = conditions
    assert (key, kind) == ("DELIVERY:STOPPED", DELIVERY_SOURCE_STOPPED)
    assert title == "Delivery file: the runtime stopped reading posts"
    assert f"Code {code}" in message and "3 lines" in message
    assert "shortened, rotated or replaced" in message
    assert "original file back" in message and "HALT" in message
    assert_plain_words(message, handoff)
    assert [e for e, _ in events] == [DELIVERY_SOURCE_STOPPED]  # journaled once, not per poll
    assert events[0][1] == {"file": str(handoff.path), "code": code, "line": 3}
    src2, _ = source(tmp_path, handoff, store)  # a restart sees it too, and journals nothing new
    with pytest.raises(SourceError, match=code):
        src2.poll()
    assert len(stopped(src2, store)[1]) == 1


def test_the_original_file_put_back_is_read_again_from_where_it_stopped(tmp_path, handoff):
    one, two = entry(1), entry(2, published=T + timedelta(seconds=5))
    handoff.append(one)
    src, store = source(tmp_path, handoff)
    assert len(take(src)) == 1
    original = handoff.path.read_bytes()
    rewrite(handoff, b"")
    with pytest.raises(SourceError, match="FILE_SHRUNK"):
        src.poll()
    rewrite(handoff, original)  # put back
    handoff.append(two)
    assert [p.post_id for p in take(src)] == [two["post_id"]]
    conditions, events = stopped(src, store)
    assert conditions == []  # the alert is resolved by the service
    assert [e for e, _ in events] == [DELIVERY_SOURCE_STOPPED, DELIVERY_SOURCE_RESUMED]
    assert events[1][1]["was"] == {"code": "FILE_SHRUNK", "line": 2}


def test_the_end_of_a_stop_is_told_once_naming_the_line_and_that_posts_may_be_late(tmp_path,
                                                                                    handoff):
    """The resume notification (the review of d68dd24, sections 6 and 8): when reading resumes
    after a stop, ONE notice, handed out once (the service notifies it), names the line reading
    resumed at and warns that the posts read now may be decided late. The silent resolution of
    the stop's alert is not enough. Kept in the source's state until handed out: a restart in
    between loses none; a poll that ends no stop tells nothing."""
    from tradingbot.runtime.sources import DELIVERY_RESUMED_TITLE

    one, two = entry(1), entry(2, published=T + timedelta(seconds=5))
    handoff.append(one)
    src, store = source(tmp_path, handoff)
    assert len(take(src)) == 1 and told(src) == []
    original = handoff.path.read_bytes()
    rewrite(handoff, b"")
    with pytest.raises(SourceError, match="FILE_SHRUNK"):
        src.poll()
    assert told(src) == []  # a stop is a condition, not a one-off event
    rewrite(handoff, original)
    handoff.append(two)
    assert [p.post_id for p in take(src)] == [two["post_id"]]
    src, _ = source(tmp_path, handoff, store)  # a restart before the service took the notice
    ((key, kind, title, message),) = told(src)
    assert key.startswith("DELIVERY:RESUMED:3:") and kind == DELIVERY_SOURCE_RESUMED
    assert title == DELIVERY_RESUMED_TITLE
    assert message.startswith("Check the position and its exits in TWS, and the journal for "
                              "the posts read from line 3 on: posts read after a stop may be "
                              "decided late.")
    assert "reads the delivery file again, from line 3: its stop at line 2 (code FILE_SHRUNK) " \
           "has ended" in message
    assert "may be decided late" in message and "refused as stale and never sent" in message
    assert ENTRY not in message and one["post_id"] not in message
    assert told(src) == []  # once
    assert take(src) == [] and told(src) == []
    resumed = [d for e, d in stopped(src, store)[1] if e == DELIVERY_SOURCE_RESUMED]
    assert resumed == [{"file": str(handoff.path), "was": {"code": "FILE_SHRUNK", "line": 2},
                        "resumed_at_line": 3}]


def test_a_notice_is_forgotten_only_once_the_service_has_written_it(tmp_path, handoff):
    """F6 (the review of 6c6dcdf, section 1b): the notices are READ by the service, and deleted
    only when it says it has written them, so a failure in between hands them out again (the
    owner told twice, never not at all); one acknowledged is never handed out again."""
    handoff.append(entry(1))
    src, store = source(tmp_path, handoff)
    take(src)
    kept = handoff.path.read_bytes()
    rewrite(handoff, b"")
    with pytest.raises(SourceError):
        src.poll()
    rewrite(handoff, kept)
    take(src)
    first = src.alert_events()
    assert len(first) == 1 and src.alert_events() == first  # not yet written: still there
    src, _ = source(tmp_path, handoff, store)  # a restart before the service wrote it
    assert src.alert_events() == first
    src.alert_events_written(["another key"])  # only the keys written are forgotten
    assert src.alert_events() == first
    src.alert_events_written([first[0][0]])
    assert src.alert_events() == []


def test_a_stop_whose_cause_changes_is_told_once_more(tmp_path, handoff):
    """N4 (the review of d68dd24): one alert key covers every cause of a stop, so the owner could
    keep seeing the first cause. When the cause changes while the source stays stopped, one more
    notice is handed out (the stop's kind): the cause before and the whole new message. The same
    cause again tells nothing."""
    from tradingbot.runtime.sources import DELIVERY_STOP_CHANGED_TITLE

    handoff.append(entry(1))
    handoff.append_raw(b'{"kind": "POST",\n')
    src, store = source(tmp_path, handoff)
    assert len(take(src)) == 1
    for _ in range(2):
        with pytest.raises(SourceError, match="NOT_JSON at line 3"):
            src.poll()
    assert told(src) == []
    rewrite(handoff, b"")  # meanwhile the file is shortened
    for _ in range(2):
        with pytest.raises(SourceError, match="FILE_SHRUNK at line 2"):
            src.poll()
    ((key, kind, title, message),) = told(src)
    assert key.startswith("DELIVERY:STOP_CHANGED:2:") and kind == DELIVERY_SOURCE_STOPPED
    assert title == DELIVERY_STOP_CHANGED_TITLE
    assert message.startswith("Engage the HALT and end the session, unless the file was "
                              "changed by mistake")  # the new stop's action first
    assert "Code FILE_SHRUNK" in message and ENTRY not in message
    assert "(The delivery source is still stopped, for another cause: before, line 3, code "\
           f"NOT_JSON.) Delivery file: {handoff.path}." in message
    assert told(src) == []
    assert [d["code"] for e, d in stopped(src, store)[1] if e == DELIVERY_SOURCE_STOPPED] == [
        "NOT_JSON", "FILE_SHRUNK"]


def test_lines_appended_after_the_consumed_prefix_are_read_as_before(tmp_path, handoff):
    """Only the consumed bytes are pinned: a post handed out but not committed, and every later
    line the collector appends, are read as before (the prefix grows with each commit)."""
    import hashlib

    one, two, three = (entry(n, published=T + timedelta(seconds=n)) for n in (1, 2, 3))
    handoff.append(one)
    src, store = source(tmp_path, handoff)
    assert [p.post_id for p in src.poll()] == [one["post_id"]]  # handed out, not committed
    handoff.append(two)
    tail = canonical(event_line("GAP", code="RATE_LIMITED", at="b", retry_after=60)) + b"\n"
    handoff.append_raw(tail)  # a line after the last post: not consumed by its commit
    assert [p.post_id for p in take(src)] == [one["post_id"], two["post_id"]]
    state = store.source_state("sp500_delivery")
    data = handoff.path.read_bytes()
    consumed = data[:-len(tail)]  # up to the end of the last committed post's line
    assert state["consumed_bytes"] == len(consumed) < len(data)
    assert state["consumed_sha256"] == hashlib.sha256(consumed).hexdigest()
    src, _ = source(tmp_path, handoff, store)  # a restart checks the same prefix
    handoff.append(three)
    assert [p.post_id for p in take(src)] == [three["post_id"]]
    assert stopped(src, store) == ([], [])


@pytest.mark.parametrize("how", ["deleted", "moved away", "gone between its size and its read"])
def test_a_missing_delivery_file_is_a_named_stop(tmp_path, handoff, monkeypatch, how):
    """N5 (the review of d68dd24): a deleted file (or one a rotation moved away before the new one
    exists) was "unreadable: FileNotFoundError", alerted only after three failed polls. It is a
    named stop now, alerted at once; the original put back, reading resumes (and is told)."""
    from tradingbot.runtime import sources

    handoff.append(entry(1))
    src, store = source(tmp_path, handoff)
    assert len(take(src)) == 1
    kept = handoff.path.read_bytes()
    if how == "deleted":
        handoff.path.unlink()
    elif how == "moved away":
        os.rename(handoff.path, handoff.folder / "delivery.jsonl.1")
    else:
        real = sources.read_private_file

        def gone(path):
            raise FileNotFoundError(2, "invented")

        monkeypatch.setattr(sources, "read_private_file", gone)
    for _ in range(2):
        with pytest.raises(SourceError, match="delivery file stopped: FILE_MISSING at line 3 "):
            src.poll()
    (kind, title, message) = src.alert_conditions()["DELIVERY:STOPPED"]
    assert (kind, title) == (DELIVERY_SOURCE_STOPPED,
                             "Delivery file: the runtime stopped reading posts")
    assert "Code FILE_MISSING: the delivery file is missing" in message
    assert message.startswith("Engage the HALT and end the session, unless the file was "
                              "changed by mistake: then put the collector's original file "
                              "back instead")
    assert_plain_words(message, handoff)
    assert [d["code"] for e, d in stopped(src, store)[1]] == ["FILE_MISSING"]  # journaled once
    if how == "gone between its size and its read":
        monkeypatch.setattr(sources, "read_private_file", real)
    else:
        fd = os.open(handoff.path, os.O_WRONLY | os.O_CREAT, 0o600)
        os.write(fd, kept)
        os.close(fd)
    handoff.append(entry(2, published=T + timedelta(seconds=9)))
    assert len(take(src)) == 1 and src.alert_conditions().get("DELIVERY:STOPPED") is None
    assert len(told(src)) == 1  # the resumption, told


def test_a_state_with_lines_read_but_no_consumed_bytes_stops_the_source(tmp_path, handoff):
    handoff.append(entry(1), entry(2, published=T + timedelta(seconds=5)))
    src, store = source(tmp_path, handoff)
    store.put_source_state("sp500_delivery", {"next_line": 2}, T)  # a state without the prefix
    with pytest.raises(SourceError, match="STATE_WITHOUT_PREFIX at line 2"):
        src.poll()
    ((_, (_, _, message)),) = src.alert_conditions().items()
    assert "new state directory" in message and str(handoff.path) in message


# ================================================================== what is a post, and when


def test_an_unterminated_last_line_is_a_write_in_progress_and_is_read_once_complete(tmp_path,
                                                                                    handoff):
    from dlv_handoff import canonical

    line = canonical(entry())
    handoff.append_raw(line[:40])
    src, _ = source(tmp_path, handoff)
    assert take(src) == []
    handoff.append_raw(line[40:])  # complete, but not yet terminated
    assert take(src) == []
    handoff.append_raw(b"\n")
    assert len(take(src)) == 1


def test_the_collectors_event_lines_are_never_posts(tmp_path, handoff):
    line = entry()
    handoff.append(event_line("START", at="a", test=False),
                   event_line("GAP", code="RATE_LIMITED", detail="X", at="b", retry_after=60),
                   event_line("GAP_END", code="RATE_LIMITED", to="c", **{"from": "b"}), line,
                   event_line("STOP", at="d", code="MAX_POLLS"))
    src, _ = source(tmp_path, handoff)
    assert [p.post_id for p in take(src)] == [line["post_id"]]
    assert src.cursor() == "5"  # the START_POINT, START, GAP and GAP_END lines and the post
    assert DELIVERY_EVENT_KINDS == {"START_POINT", "START", "STOP", "GAP", "GAP_END"}


# ================================================================== the heartbeat, accepted early


def _read_all(tmp_path: Path, lines: list, name: str) -> dict:
    """Everything the source makes of ``lines`` (two polls, every post committed): the posts, the
    collector's journaled lines, the conditions, the stops; line numbers and the file's path as
    written."""
    h = Handoff(tmp_path / name)
    for line in lines:
        if isinstance(line, bytes):
            h.append_raw(line)
        else:
            h.append(line)
    src, store = source(tmp_path / name, h)
    posts = take(src)
    with pytest.raises(SourceError):
        src.poll()
    journal = {"events": [(e["event"], e["detail"]) for e in store.events()],
               "conditions": src.alert_conditions()}
    text = json.dumps({"posts": [p.model_dump(mode="json") for p in posts],
                       "journal": journal}).replace(str(h.path), "<file>")
    return {"text": text, "cursor": src.cursor(), "journal": json.dumps(journal)}


def test_a_file_with_alive_lines_reads_exactly_like_the_same_file_without_them(tmp_path):
    """The review of d68dd24 (section 4): the collector will one day write a heartbeat line,
    ``ALIVE``; this runtime accepts it now, so a collector updated first does not stop it
    (UNKNOWN_KIND). Accepted and read past: the same posts, the same journal (no row for an ALIVE
    line, whatever it carries), the same conditions and the same stop as the same file without
    them, line numbers aside."""
    published = [T + timedelta(seconds=10 * n) for n in range(4)]
    base = [event_line("START", at="2026-12-09T14:59:30Z", test=False), entry(1),
            event_line("GAP", code="RATE_LIMITED", at="2026-12-09T15:00:05Z", retry_after=60,
                       **{"from": "2026-12-09T15:00:00Z"}),
            entry(2, published=published[1]),
            event_line("GAP_END", code="RATE_LIMITED", to="2026-12-09T15:00:15Z",
                       **{"from": "2026-12-09T15:00:05Z"}),
            entry(1),  # the same version again
            event_line("STOP", at="2026-12-09T15:00:20Z", code="STOPPED_BY_OWNER"),
            event_line("START", at="2026-12-09T15:00:25Z", test=False),
            entry(3, published=published[3]),
            event_line("STOP", at="2026-12-09T15:00:40Z", code="STOPPED_BY_OWNER"),
            event_line("START", at="2026-12-09T15:00:45Z", test=True),  # a heartbeat never ends it
            entry(4, published=T + timedelta(seconds=50))]
    alive = [event_line("ALIVE", at=f"2026-12-09T15:00:{n:02d}Z", polls=n) for n in range(12)]
    alive[5]["note"] = ENTRY  # a line is never trusted: whatever it carries is never copied
    mixed, where = [], {1: 1}
    for n, line in enumerate(base):
        mixed.append(alive[n])
        mixed.append(line)
        where[len(mixed) + 1] = n + 2  # its line in each file (line 1: the fixture's START_POINT)
    without = _read_all(tmp_path, [event_line("START_POINT", at="x", mode="WINDOW_START",
                                              since_id_set=False), *base], "without")
    with_alive = _read_all(tmp_path, [event_line("START_POINT", at="x", mode="WINDOW_START",
                                                 since_id_set=False), *mixed], "with")
    mapped = re.sub(r'([Ll]ine |"line": )(\d+)', lambda m: m.group(1) + str(where[int(m.group(2))]),
                    with_alive["text"])
    assert mapped == without["text"]
    assert where[int(with_alive["cursor"])] == int(without["cursor"])  # its last consumed line
    journal = with_alive["journal"].replace(str(tmp_path), "<tmp>")  # its folder's name aside
    assert "ALIVE" not in journal and ENTRY not in journal
    assert '"COLLECTOR_TEST_MODE_POST"' in without["text"]  # the stop itself is compared too


def test_alive_is_not_a_journaled_kind():
    from tradingbot.runtime.sources import DELIVERY_QUIET_KINDS

    assert DELIVERY_QUIET_KINDS == {"ALIVE"} and not DELIVERY_QUIET_KINDS & DELIVERY_EVENT_KINDS


# ================================================================== the collector's own lines (C3)


def collector_events(store) -> list[dict]:
    return [e["detail"] for e in store.events() if e["event"] == DELIVERY_COLLECTOR_EVENT]


def test_each_collector_line_is_journaled_once_by_codes_and_times_only(tmp_path, handoff):
    """C3: the collector's START (with its test flag), GAP, GAP_END and STOP lines are journaled,
    each once (also across polls and a restart), by line number, codes, times and counts; a
    value that is not a code is never copied (the GAP's free-text detail is not journaled)."""
    line = entry()
    handoff.append(event_line("START", at="2026-12-09T14:59:30Z", cadence_regular_seconds=30,
                              cadence_outside_seconds=300, test=False),
                   event_line("GAP", code="RATE_LIMITED", detail=ENTRY, at="2026-12-09T15:00:00Z",
                              retry_after=60, **{"from": "2026-12-09T14:59:30Z"}),
                   event_line("GAP_END", code="RATE_LIMITED", to="2026-12-09T15:01:00Z",
                              **{"from": "2026-12-09T15:00:00Z"}),
                   line, event_line("STOP", at="2026-12-09T15:02:00Z", code=EDIT))
    src, store = source(tmp_path, handoff)
    assert [p.post_id for p in take(src)] == [line["post_id"]]
    assert take(src) == []
    src, _ = source(tmp_path, handoff, store)  # a restart journals nothing again
    assert take(src) == []
    journaled = collector_events(store)
    assert [(e["line"], e["kind"]) for e in journaled] == [
        (1, "START_POINT"), (2, "START"), (3, "GAP"), (4, "GAP_END"), (6, "STOP")]
    start, gap, gap_end, stop = (e["fields"] for e in journaled[1:])
    assert start["test"] is False and start["cadence_regular_seconds"] == 30
    assert (gap["code"], gap["at"], gap["from"], gap["retry_after"]) == (
        "RATE_LIMITED", "2026-12-09T15:00:00Z", "2026-12-09T14:59:30Z", 60)
    assert "detail" not in gap and gap_end["to"] == "2026-12-09T15:01:00Z"
    assert stop["code"] == "<not a code>"  # a STOP line naming text: never copied
    from tradingbot.runtime.sources import collector_fields
    assert collector_fields({"kind": "STOP", "code": "Short words here."})["code"] == (
        "<not a code>")  # a short sentence is not a code either
    assert collector_fields({"kind": "GAP", "at": "2026-12-09T15:00:00.000000Z", "code": "X_1",
                             "retry_after": 60.5, "test": None}) == {
        "kind": "GAP", "at": "2026-12-09T15:00:00.000000Z", "code": "X_1", "retry_after": 60.5,
        "test": None}
    assert all(e["file"] == str(handoff.path) for e in journaled)
    text = json.dumps(journaled) + json.dumps(src.alert_conditions())
    assert ENTRY not in text and EDIT not in text
    handoff.append(event_line("START", at="2026-12-09T15:05:00Z", test=False))
    take(src)
    assert [e["line"] for e in collector_events(store)][-2:] == [6, 7]  # only the new line


def conditions_of(src) -> dict:
    return {k: (kind, message) for k, (kind, _, message) in src.alert_conditions().items()}


def test_a_stopped_collector_no_longer_looks_like_no_posts(tmp_path, handoff):
    """C3: with no START line, or a STOP after the last START, the collector is not delivering:
    named in plain words (when, its code, the line and the file, what to do) until it starts
    again. Its posts are still read meanwhile (nothing stops the source)."""
    src, _ = source(tmp_path, handoff)
    take(src)
    ((key, (kind, message)),) = conditions_of(src).items()
    assert (key, kind) == ("DELIVERY:COLLECTOR_STOPPED", DELIVERY_COLLECTOR_STOPPED)
    assert "holds no START line" in message and str(handoff.path) in message
    handoff.append(event_line("START", at="2026-12-09T14:59:30Z", test=False))
    take(src)
    assert conditions_of(src) == {}  # delivering: nothing to say
    line = entry()
    handoff.append(line, event_line("STOP", at="2026-12-09T15:02:00Z", code="MAX_POLLS"))
    assert [p.post_id for p in take(src)] == [line["post_id"]]
    ((key, (kind, message)),) = conditions_of(src).items()
    assert key == "DELIVERY:COLLECTOR_STOPPED"
    assert "stopped delivering at 2026-12-09T15:02:00Z (code MAX_POLLS; line 4" in message
    assert "not \"no posts\"" in message and "Start the collector again" in message
    assert "unchanged" in message and ENTRY not in message
    handoff.append(event_line("START", at="2026-12-09T15:03:00Z", test=False))
    take(src)
    assert conditions_of(src) == {}


def test_the_collectors_failing_reads_and_its_test_mode_are_named_while_they_last(tmp_path,
                                                                                   handoff):
    handoff.append(event_line("START", at="2026-12-09T14:59:30Z", test=True))
    src, _ = source(tmp_path, handoff)
    take(src)
    ((key, (kind, message)),) = conditions_of(src).items()
    assert (key, kind) == ("DELIVERY:COLLECTOR_TEST", DELIVERY_COLLECTOR_TEST_MODE)
    assert "TEST MODE at 2026-12-09T14:59:30Z (line 2)" in message and "invented" in message
    handoff.append(event_line("GAP", code="AUTH_FAILED", detail="x", at="2026-12-09T15:00:00Z",
                              retry_after=None, **{"from": "2026-12-09T14:59:45Z"}))
    take(src)
    assert set(conditions_of(src)) == {"DELIVERY:COLLECTOR_TEST", "DELIVERY:COLLECTOR_GAP"}
    kind, message = conditions_of(src)["DELIVERY:COLLECTOR_GAP"]
    assert kind == DELIVERY_COLLECTOR_GAP
    assert "failing since 2026-12-09T15:00:00Z (code AUTH_FAILED; its last good read " \
           "2026-12-09T14:59:45Z; line 3" in message
    assert "refused as stale" in message and str(handoff.path) in message
    handoff.append(event_line("GAP_END", code="AUTH_FAILED", to="2026-12-09T15:01:00Z",
                              **{"from": "2026-12-09T15:00:00Z"}),
                   event_line("STOP", at="2026-12-09T15:02:00Z", code="STOPPED_BY_OWNER"),
                   event_line("START", at="2026-12-09T15:03:00Z", test=False))
    take(src)
    assert conditions_of(src) == {}  # the gap closed, a real run started


# ================================================================== the collector in test mode (N3)


def with_a_test_mode_run(handoff: Handoff) -> tuple[dict, dict, dict]:
    """A real run with one post, then a run in TEST MODE with two (invented) posts."""
    real, invented, more = (entry(n, published=T + timedelta(seconds=10 * n)) for n in (1, 2, 3))
    handoff.append(event_line("START", at="2026-12-09T14:59:30Z", test=False), real,
                   event_line("STOP", at="2026-12-09T15:00:15Z", code="STOPPED_BY_OWNER"),
                   event_line("START", at="2026-12-09T15:00:16Z", test=True), invented, more)
    return real, invented, more


def test_a_post_of_a_collector_in_test_mode_stops_the_source(tmp_path, handoff):
    """N3 (the review of d68dd24): a collector started in test mode writes invented posts, and a
    genuine-post session must never act on them. Unless the session is marked a rehearsal, the
    source stops at the first post of the test-mode run (a stop with its own plain words); the
    posts before it are read."""
    from tradingbot.runtime.sources import DELIVERY_TEST_MODE_POST

    real, invented, _ = with_a_test_mode_run(handoff)
    src, store = source(tmp_path, handoff)
    assert [p.post_id for p in take(src)] == [real["post_id"]]
    for _ in range(2):
        with pytest.raises(SourceError, match=f"stopped: {DELIVERY_TEST_MODE_POST} at line 6 "):
            src.poll()
    assert src.cursor() == "3"
    conditions = conditions_of(src)
    assert set(conditions) == {"DELIVERY:STOPPED", "DELIVERY:COLLECTOR_TEST"}
    kind, message = conditions["DELIVERY:STOPPED"]
    assert kind == DELIVERY_SOURCE_STOPPED
    assert f"Line 6, code {DELIVERY_TEST_MODE_POST}: a post the S&P 500 collector wrote in " \
           "TEST MODE (its current run, whose START on line 5 has test = true)" in message
    assert "not marked a rehearsal, so the runtime acts on none of them" in message
    assert "Engage the HALT and end the session" in message and "is not a valid" not in message
    assert_plain_words(message, handoff)
    assert invented["post_id"] not in message
    test_kind, test_message = conditions["DELIVERY:COLLECTOR_TEST"]
    assert test_kind == DELIVERY_COLLECTOR_TEST_MODE
    assert "not marked a rehearsal, so the runtime stops at the first of its posts" \
        in test_message
    assert stopped(src, store)[1] == [(DELIVERY_SOURCE_STOPPED, {
        "file": str(handoff.path), "code": DELIVERY_TEST_MODE_POST, "line": 6})]


def test_a_rehearsal_reads_the_posts_of_a_collector_in_test_mode_as_before(tmp_path, handoff):
    real, invented, more = with_a_test_mode_run(handoff)
    src, _ = source(tmp_path, handoff, rehearsal=True)
    assert [p.post_id for p in take(src)] == [real["post_id"], invented["post_id"],
                                              more["post_id"]]
    ((key, (kind, message)),) = conditions_of(src).items()  # alerted, as before; no stop
    assert (key, kind) == ("DELIVERY:COLLECTOR_TEST", DELIVERY_COLLECTOR_TEST_MODE)
    assert "marked a rehearsal ([source] rehearsal = true), so it acts on them" in message
    assert message.startswith("Nothing to do in a rehearsal.")


@pytest.mark.parametrize("rehearsal", [False, True])
def test_the_posts_of_an_ended_test_mode_run_are_read_past_and_never_acted_on(tmp_path, handoff,
                                                                               rehearsal):
    """F2 (the review of 6c6dcdf, section 2): a test-mode run that has ENDED (a later START has
    test false) no longer stops the source: its posts are read past, never handed on (so never
    acted on), whatever time they carry (one is dated a day ahead, its id matching), each
    journaled once by its line and code, and ONE notice is handed out; a restart journals and tells
    nothing again. Before, such a run anywhere in the file stopped every session for good. A
    rehearsal reads them as before."""
    from tradingbot.runtime.sources import (
        DELIVERY_POST_READ_PAST,
        DELIVERY_READ_PAST_TITLE,
        DELIVERY_TEST_MODE_RUN_ENDED,
    )

    ahead = T + timedelta(days=1)
    invented, future = entry(1), post_line(snowflake(ahead, 2), ahead, ahead, text=ENTRY)
    real = entry(3, published=T + timedelta(seconds=30))
    handoff.append(event_line("START", at="a", test=True), invented, future,
                   event_line("STOP", at="b", code="MAX_POLLS"),
                   event_line("START", at="c", test=False), real)
    src, store = source(tmp_path, handoff, rehearsal=rehearsal)
    posts = take(src)
    if rehearsal:  # as before: handed on (the rehearsal acts on them)
        assert [p.post_id for p in posts] == [invented["post_id"], future["post_id"],
                                              real["post_id"]]
        assert told(src) == []
        return
    assert [p.post_id for p in posts] == [real["post_id"]] and src.cursor() == "7"
    assert src.alert_conditions() == {}  # no stop; the current run is a real one
    read_past = [e["detail"] for e in store.events() if e["event"] == DELIVERY_POST_READ_PAST]
    assert read_past == [
        {"file": str(handoff.path), "line": n, "code": DELIVERY_TEST_MODE_RUN_ENDED,
         "start_line": 2} for n in (3, 4)]
    ((key, kind, title, message),) = told(src)
    assert (kind, title) == (DELIVERY_POST_READ_PAST, DELIVERY_READ_PAST_TITLE)
    assert key.startswith("DELIVERY:READ_PAST:3:")
    assert message.startswith("Nothing was acted on. 2 post(s), lines 3 to 4, code "
                              f"{DELIVERY_TEST_MODE_RUN_ENDED}: ")
    assert ENTRY not in message and invented["post_id"] not in message
    assert take(src) == [] and told(src) == []
    src, _ = source(tmp_path, handoff, store)  # a restart: nothing journaled or told again
    assert take(src) == [] and told(src) == []
    assert len([e for e in store.events() if e["event"] == DELIVERY_POST_READ_PAST]) == 2


def test_a_test_mode_run_followed_only_by_test_mode_runs_has_not_ended(tmp_path, handoff):
    """Only a later START with test FALSE ends a test-mode run: one test run after another, and
    the first one's post still stops the source."""
    handoff.append(event_line("START", at="a", test=True), entry(1),
                   event_line("START", at="b", test=True), entry(2, published=T + timedelta(9)))
    src, _ = source(tmp_path, handoff)
    with pytest.raises(SourceError, match="COLLECTOR_TEST_MODE_POST at line 3 "):
        src.poll()


def test_a_stop_at_a_test_mode_post_ends_when_the_run_ends(tmp_path, handoff):
    """The current run in test mode stops the source at its post; once the collector starts a run
    that is not in test mode, that run has ended: the post is read past and reading resumes."""
    invented, real = entry(1), entry(2, published=T + timedelta(seconds=30))
    handoff.append(event_line("START", at="a", test=True), invented)
    src, store = source(tmp_path, handoff)
    with pytest.raises(SourceError, match="COLLECTOR_TEST_MODE_POST at line 3 "):
        src.poll()
    handoff.append(event_line("STOP", at="b", code="MAX_POLLS"),
                   event_line("START", at="c", test=False), real)
    assert [p.post_id for p in take(src)] == [real["post_id"]]
    assert src.alert_conditions() == {}
    assert sorted(kind for _, kind, _, _ in told(src)) == [
        "DELIVERY_POST_READ_PAST", "DELIVERY_SOURCE_RESUMED"]  # each told once
    events = [e["event"] for e in store.events()
              if e["event"] in ("DELIVERY_SOURCE_STOPPED", "DELIVERY_SOURCE_RESUMED",
                                "DELIVERY_POST_READ_PAST")]
    assert events == ["DELIVERY_SOURCE_STOPPED", "DELIVERY_POST_READ_PAST",
                      "DELIVERY_SOURCE_RESUMED"]


def test_a_test_mode_run_ends_at_the_next_start(tmp_path, handoff):
    """A test-mode run with no post, then a real run: its posts are read (the run ended)."""
    line = entry()
    handoff.append(event_line("START", at="a", test=True), event_line("STOP", at="b", code="X"),
                   event_line("START", at="c", test=False), line)
    src, _ = source(tmp_path, handoff)
    assert [p.post_id for p in take(src)] == [line["post_id"]]
    assert conditions_of(src) == {}


@pytest.mark.parametrize("value", ["true", 1, None, "missing"])
def test_a_start_whose_test_flag_is_not_a_real_boolean_stops_the_source(tmp_path, handoff,
                                                                         value):
    """As C1 for the post's three checks: a "true" or a 1 must never read as "not in test mode";
    nor may a START that does not say."""
    start = event_line("START", at="a", test=False)
    if value == "missing":
        del start["test"]
    else:
        start["test"] = value
    good, after = entry(1), entry(2, published=T + timedelta(seconds=9))
    handoff.append(good, start, after)
    src, _ = source(tmp_path, handoff, rehearsal=True)  # whatever the session's mark
    assert [p.post_id for p in take(src)] == [good["post_id"]]
    with pytest.raises(SourceError, match="NOT_A_BOOLEAN:test at line 3 "):
        src.poll()


@pytest.mark.parametrize("mark", [None, False, True])
def test_the_assembly_gives_the_source_the_configs_mark(tmp_path, handoff, mark):
    raw = _raw(tmp_path, "paper", PAPER_MAPPING, source={
        **handoff.source_table(), **({} if mark is None else {"rehearsal": mark})})
    src = A.build_source(parse_config(raw, base=tmp_path),
                         RuntimeStore(tmp_path / "state" / "runtime.sqlite3"))
    assert type(src) is DeliveryFileSource and src.rehearsal is (mark is True)


def _run_lines(sequence: str) -> list[dict]:
    """The collector's event lines named by ``sequence`` ("START GAP STOP START"), a minute
    apart; a START's test flag is false."""
    fields = {"START": {"test": False}, "STOP": {"code": "STOPPED_BY_OWNER"},
              "GAP": {"code": "RATE_LIMITED", "retry_after": 60},
              "GAP_END": {"code": "RATE_LIMITED"}}
    out, at = [], datetime(2026, 12, 9, 14, 0, tzinfo=UTC)
    for word in sequence.split():
        stamp = at.isoformat().replace("+00:00", "Z")
        times = {"to": stamp, "from": stamp} if word == "GAP_END" else {"at": stamp} \
            if word != "GAP" else {"at": stamp, "from": stamp}
        out.append(event_line(word, **fields[word], **times))
        at += timedelta(minutes=1)
    return out


@pytest.mark.parametrize(("sequence", "named"), [
    ("START GAP STOP START", set()),  # the review's own sequence: a healthy new run
    ("START GAP START", set()),  # a run that died with its gap open, then a new one
    ("START GAP STOP START GAP", {"DELIVERY:COLLECTOR_GAP"}),  # the new run's own gap
    ("START GAP", {"DELIVERY:COLLECTOR_GAP"}),
    ("START GAP STOP", {"DELIVERY:COLLECTOR_GAP", "DELIVERY:COLLECTOR_STOPPED"}),  # the last run
    ("START GAP GAP_END STOP START GAP GAP_END", set()),
    ("GAP", {"DELIVERY:COLLECTOR_GAP", "DELIVERY:COLLECTOR_STOPPED"}),  # no START: every line
])
def test_the_collectors_failing_reads_are_judged_in_its_current_run_only(tmp_path, handoff,
                                                                          sequence, named):
    """N2 (the review of d68dd24): only the GAP and GAP_END lines after the collector's last START
    count. Before, a GAP of an earlier run, never closed because that run stopped, reported a
    healthy new run as "reads failing" for the rest of the session."""
    handoff.append(*_run_lines(sequence))
    src, _ = source(tmp_path, handoff)
    take(src)
    assert set(conditions_of(src)) == named
    if "DELIVERY:COLLECTOR_GAP" in named:  # the line named is the current run's own gap
        last_gap = 1 + len(sequence.split()) - sequence.split()[::-1].index("GAP")
        assert f"; line {last_gap}):" in conditions_of(src)[
            "DELIVERY:COLLECTOR_GAP"][1]


# ================================================================== a bad line (C4)

DEEP = 100_000  # the review's own example: beyond the JSON decoder's limit, below the cap


@pytest.mark.parametrize(("what", "raw", "code"), [
    ("not JSON", b'{"kind": "POST",\n', "NOT_JSON"),
    ("a JSON list", b"[1, 2]\n", "NOT_AN_OBJECT"),
    ("an unknown kind", b'{"kind":"READING","seq":1}\n', "UNKNOWN_KIND"),
    # a line with every field of a post but another kind (a line of the review's own record,
    # for example) or none: never taken as a post
    ("a post's fields under another kind", "set:kind=READING", "UNKNOWN_KIND"),
    ("a post's fields with no kind", "drop:kind", "UNKNOWN_KIND"),
    ("a POST without its receipt time", "drop:received_at", "MISSING_FIELD:received_at"),
    ("a POST without its text", "drop:text", "MISSING_FIELD:text"),
    ("a POST with a naive time", "set:published_at=2026-12-09T15:00:01", "INVALID_FIELD"),
    ("a POST whose time is no time", "set:published_at=soon", "INVALID_FIELD:published_at"),
    ("a first revision with an edit time", "set:revised_at=2026-12-09T15:00:09Z",
     "INVALID_FIELD"),
    ("a text longer than the model takes", "long text", "INVALID_FIELD:text"),
    # every exception is the source's own (the review: RecursionError escaped the catch list)
    ("a deeply nested line", b"[" * DEEP + b"\n", "NESTED_TOO_DEEP"),
    ("a POST nested deeply", b'{"kind":"POST","links":' + b"[" * DEEP + b"]" * DEEP + b"}\n",
     "NESTED_TOO_DEEP"),
    ("not UTF-8", b'{"kind":"POST","text":"\xff\xfe"}\n', "NOT_UTF8"),
    ("a line longer than the cap", "pad", "LINE_TOO_LONG"),
])
def test_a_bad_line_delivers_the_valid_posts_before_it_then_stops_the_source(tmp_path, handoff,
                                                                               what, raw, code):
    """C4: the valid posts before a bad line are handed out (before, the whole poll failed and a
    publisher's close followed by a bad line was never read); then the source stops at that line,
    names it in plain words at once (the same poll) and is journaled once; nothing after it is
    read. Every exception of a line is the source's own error, by code and field names only."""
    import re

    good, later = entry(1), entry(3, published=T + timedelta(seconds=20))
    if raw == "pad":
        raw = canonical({**entry(2), "pad": "x" * DELIVERY_MAX_LINE_BYTES}) + b"\n"
    elif raw == "long text":  # the model's own limit; its error would quote the text
        raw = canonical({**entry(2), "text": ENTRY * 400}) + b"\n"
    elif isinstance(raw, str):
        bad = entry(2, published=T + timedelta(seconds=9))
        op, arg = raw.split(":", 1)
        if op == "drop":
            del bad[arg]
        else:
            key, value = arg.split("=", 1)
            bad[key] = value
        raw = canonical(bad) + b"\n"
    handoff.append(good)
    handoff.append_raw(raw)
    handoff.append(later)
    src, store = source(tmp_path, handoff)
    assert [p.post_id for p in take(src)] == [good["post_id"]]
    assert src.cursor() == "2"
    ((_, _, message),) = (c for k, c in src.alert_conditions().items() if k == "DELIVERY:STOPPED")
    for _ in range(2):
        with pytest.raises(SourceError, match=rf"stopped: {re.escape(code)} at line 3 "):
            src.poll()
    assert src.cursor() == "2"  # the valid post after it is never handed out
    assert f"Line 3, code {code}: not a valid delivery line." in message
    assert "Every valid post before it has been read; no post at or after line 3 is read" \
        in message
    assert "Engage the HALT and end the session; leave the collector's file exactly as it is" \
        in message  # N1: never "repair or remove the line"
    assert ("collector was updated" in message) == (code == "UNKNOWN_KIND")
    assert_plain_words(message, handoff)
    events = stopped(src, store)[1]
    assert events == [(DELIVERY_SOURCE_STOPPED, {"file": str(handoff.path), "code": code,
                                                 "line": 3})]


@pytest.mark.parametrize(("text", "longer"), [("x" * 20_001, True), ("é" * 20_001, True),
                                               ("x" * 20_000, None), (5, False), (None, False)])
def test_a_text_over_the_models_limit_is_named_in_words(tmp_path, handoff, text, longer):
    """The review of d68dd24 (sections 6 and 8): a post longer than the model takes stops the
    source like any bad line, and the owner's message says so in words, "longer than 20,000
    characters", not only INVALID_FIELD:text; never for another invalid text, never the text."""
    good = entry(1)
    handoff.append(good, {**entry(2, published=T + timedelta(seconds=9)), "text": text})
    src, _ = source(tmp_path, handoff)
    posts = take(src)
    if longer is None:  # at the limit: read
        assert len(posts) == 2 and src.alert_conditions().get("DELIVERY:STOPPED") is None
        return
    assert [p.post_id for p in posts] == [good["post_id"]]
    (_, _, message) = src.alert_conditions()["DELIVERY:STOPPED"]
    assert "code INVALID_FIELD:text: not a valid delivery line." in message
    assert ("Its text is longer than 20,000 characters, the most this runtime's post model "
            "takes" in message) is longer
    assert "xxxxxxxxxx" not in message and "éééééééééé" not in message


def test_the_text_limit_is_read_from_the_model_with_a_default():
    """F6 (the review of 6c6dcdf, section 8): the limit is read when the module is imported, by
    every mode; a model that expresses it otherwise (no ``text`` field, no ``max_length``) gives
    the default instead of breaking the import."""
    from pydantic import BaseModel, Field

    from tradingbot.runtime.sources import DELIVERY_TEXT_LIMIT, text_limit

    class Shorter(BaseModel):
        text: str = Field(max_length=5)

    class Unbounded(BaseModel):
        text: str

    class Renamed(BaseModel):
        body: str = Field(max_length=5)

    assert DELIVERY_TEXT_LIMIT == text_limit() == 20_000
    assert text_limit(Shorter) == 5
    assert text_limit(Unbounded) == text_limit(Renamed) == text_limit(object) == 20_000


def test_another_field_over_its_limit_is_not_named_as_a_long_text(tmp_path, handoff):
    handoff.append({**entry(1), "post_id": "1" * 129})
    src, _ = source(tmp_path, handoff)
    with pytest.raises(SourceError, match="INVALID_FIELD:post_id at line 2"):
        src.poll()
    (_, _, message) = src.alert_conditions()["DELIVERY:STOPPED"]
    assert "longer than" not in message


def test_a_repaired_line_is_read_and_the_reading_goes_on(tmp_path, handoff):
    """The mechanism only (a stop is not sticky): no message of the runtime ever advises changing
    the collector's file (N1, below)."""
    good, fixed, later = (entry(n, published=T + timedelta(seconds=n)) for n in (1, 2, 3))
    handoff.append(good)
    before = handoff.path.read_bytes()
    handoff.append_raw(b'{"kind": "POST",\n')
    handoff.append(later)
    src, store = source(tmp_path, handoff)
    assert len(take(src)) == 1
    with pytest.raises(SourceError, match="NOT_JSON at line 3"):
        src.poll()
    rewrite(handoff, before + canonical(fixed) + b"\n" + canonical(later) + b"\n")  # repaired
    assert [p.post_id for p in take(src)] == [fixed["post_id"], later["post_id"]]
    assert src.alert_conditions().get("DELIVERY:STOPPED") is None
    assert [e for e, _ in stopped(src, store)[1]] == [DELIVERY_SOURCE_STOPPED,
                                                       DELIVERY_SOURCE_RESUMED]


def test_an_unterminated_tail_longer_than_a_line_can_be_stops_the_source(tmp_path, handoff):
    """A write in progress is never that long: the tail after the last newline is judged as a
    line once it exceeds the cap."""
    good = entry()
    handoff.append(good)
    handoff.append_raw(b"x" * (DELIVERY_MAX_LINE_BYTES + 1))
    src, _ = source(tmp_path, handoff)
    assert len(take(src)) == 1
    with pytest.raises(SourceError, match="LINE_TOO_LONG at line 3"):
        src.poll()


def test_a_file_larger_than_the_cap_is_not_read(tmp_path, handoff, monkeypatch):
    from tradingbot.runtime import sources

    handoff.append(entry())
    size = handoff.path.stat().st_size
    monkeypatch.setattr(sources, "DELIVERY_MAX_FILE_BYTES", size - 1)
    reads, real = [], sources.read_private_file
    monkeypatch.setattr(sources, "read_private_file", lambda p: reads.append(p) or real(p))
    src, _ = source(tmp_path, handoff)
    with pytest.raises(SourceError, match="FILE_TOO_LARGE at line 1"):
        src.poll()
    assert reads == []  # refused by its size, before it is read
    ((_, _, message),) = (c for k, c in src.alert_conditions().items() if k == "DELIVERY:STOPPED")
    assert f"holds {size} bytes, more than the {size - 1} bytes" in message
    assert_plain_words(message, handoff)
    monkeypatch.setattr(sources, "DELIVERY_MAX_FILE_BYTES", size)  # at the cap: read
    assert len(take(src)) == 1


def test_a_line_already_consumed_that_no_longer_reads_stops_before_anything(tmp_path, handoff,
                                                                            monkeypatch):
    """A rule that changed under a running state (an update of this runtime): a line before the
    cursor that no longer reads stops the source before any later post is handed out."""
    from tradingbot.runtime import sources

    one, two = entry(1), entry(2, published=T + timedelta(seconds=5))
    handoff.append(one)
    src, _ = source(tmp_path, handoff)
    assert len(take(src)) == 1
    handoff.append(two)
    real = sources.delivery_post

    def stricter(record, **kw):
        if record["post_id"] == one["post_id"]:
            raise sources.DeliveryLineError("NOT_A_BOOLEAN:is_repost")
        return real(record, **kw)

    monkeypatch.setattr(sources, "delivery_post", stricter)
    with pytest.raises(SourceError, match="NOT_A_BOOLEAN:is_repost at line 2"):
        src.poll()
    assert src.cursor() == "2"


@pytest.mark.parametrize("where", ["reading the file", "reading a line"])
def test_every_exception_is_the_sources_own_error_and_says_so(tmp_path, handoff, monkeypatch,
                                                               where):
    from tradingbot.runtime import sources

    handoff.append(entry())
    src, _ = source(tmp_path, handoff)

    def broken(*args, **kwargs):
        raise MemoryError

    monkeypatch.setattr(sources, "read_private_file" if where == "reading the file"
                        else "delivery_post", broken)
    code, line = ("UNEXPECTED", 1) if where == "reading the file" else ("UNREADABLE", 2)
    with pytest.raises(SourceError, match=f"delivery file stopped: {code}:MemoryError at line "
                                          f"{line} "):
        src.poll()
    ((_, _, message),) = (c for k, c in src.alert_conditions().items() if k == "DELIVERY:STOPPED")
    assert "MemoryError" in message and str(handoff.path) in message


# ================================================================== the owner-only rule


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604, 0o660])
def test_a_delivery_file_others_can_read_is_not_read_at_any_poll(tmp_path, handoff, mode):
    line = entry()
    handoff.append(line)
    src, _ = source(tmp_path, handoff)
    os.chmod(handoff.path, mode)  # opened to others mid-session
    with pytest.raises(SourceError, match="delivery file refused: .*group/world accessible"):
        src.poll()
    assert src.cursor() == "0"
    os.chmod(handoff.path, 0o600)  # private again: read
    assert [p.post_id for p in take(src)] == [line["post_id"]]


def test_a_delivery_file_of_another_user_or_a_symlink_is_refused(tmp_path, handoff,
                                                                  monkeypatch):
    handoff.append(entry())
    src, _ = source(tmp_path, handoff)
    real = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: real + 1)
    with pytest.raises(SourceError, match="must be owned by the user"):
        src.poll()
    monkeypatch.setattr(os, "getuid", lambda: real)
    target = tmp_path / "elsewhere.jsonl"
    target.write_bytes(handoff.path.read_bytes())
    os.chmod(target, 0o600)
    handoff.path.unlink()
    handoff.path.symlink_to(target)
    with pytest.raises(SourceError, match="not a symlink"):
        src.poll()


def test_paper_mode_refuses_a_delivery_file_others_can_read_before_any_session(tmp_path,
                                                                                handoff):
    from test_dlv_shared import invented_order_config

    raw = _raw(tmp_path, "paper", PAPER_MAPPING, source=handoff.source_table())
    config = parse_config(raw, base=tmp_path)
    # the path _raw names, naming paper-runtime-1: with the delivery format the assembly reads the
    # order config first (DECIDED 100: the collector's file for the one-share experiment only)
    invented_order_config(tmp_path, tmp_path / "orders-state")
    os.chmod(handoff.path, 0o644)
    built = []
    with pytest.raises(ConfigError, match="paper mode: the replay file .* group/world accessible"):
        A.build_service(config, session_factory=lambda cfg: built.append(cfg))
    assert built == []  # refused before any order session


# ================================================================== reads that one file only


def test_the_source_opens_the_delivery_file_and_nothing_else_of_the_private_root(tmp_path,
                                                                                  handoff):
    """The sealed review's independence: the owner's record and every other file of the private
    root beside the delivery file are never opened, listed or changed by the runtime's source;
    the delivery file only read."""
    before = handoff.review_files()
    handoff.append(entry(1), entry(2, published=T + timedelta(seconds=5)))
    store = RuntimeStore(tmp_path / "state" / "runtime.sqlite3")
    with opened_paths() as seen:
        src, _ = source(tmp_path, handoff, store)
        take(src)
        take(src)
    handoff.append(entry(3, published=T + timedelta(seconds=9)))  # the collector writes (not us)
    with opened_paths() as later:
        assert len(take(src)) == 1
    seen += later
    root = inside(seen, handoff.folder)
    assert root and {path for _, path, _ in root} == {os.path.realpath(handoff.path)}
    assert all(event == "open" and not writes for event, _, writes in root)
    assert handoff.digests() == before  # the review's files untouched


def test_the_runtime_source_makes_no_request_only_the_collector_reads_the_timeline(tmp_path,
                                                                                   handoff,
                                                                                   monkeypatch):
    calls = []

    class Recording:
        def __call__(self, *args, **kwargs):
            calls.append(args)
            raise AssertionError("a request was sent by the runtime's source")

    monkeypatch.setattr(A, "UrllibTransport", Recording)
    monkeypatch.setattr(A, "XTimelineSource", lambda **kw: calls.append(kw) or None)
    raw = _raw(tmp_path, "paper", PAPER_MAPPING, source=handoff.source_table())
    config = parse_config(raw, base=tmp_path)
    handoff.append(entry())
    src = A.build_source(config, RuntimeStore(tmp_path / "state" / "runtime.sqlite3"),
                         transport=Recording())
    assert type(src) is DeliveryFileSource and not hasattr(src, "transport")
    assert len(take(src)) == 1 and calls == []


# ================================================================== the config


def test_posts_stays_the_default_format(tmp_path):
    for mode, mapping in (("mock", PAPER_MAPPING), ("paper", PAPER_MAPPING)):
        config = parse_config(_raw(tmp_path, mode, mapping), base=tmp_path)
        assert config.source.format == "posts"
        assert type(A.build_source(config, RuntimeStore(tmp_path / f"{mode}.sqlite3"))) \
            is ReplayFileSource


@pytest.mark.parametrize("mode", ["mock", "shadow"])
def test_the_delivery_format_is_refused_outside_paper_mode(tmp_path, handoff, mode):
    raw = _raw(tmp_path, mode, source=handoff.source_table())
    with pytest.raises(ConfigError, match=f'format = "{DELIVERY_FORMAT}" .* mode = "paper" only'):
        parse_config(raw, base=tmp_path)
    # and again at the assembly, for a config built around the parser
    mock = parse_config(_raw(tmp_path), base=tmp_path)
    forged = mock.model_copy(update={"source": mock.source.model_copy(
        update={"file": handoff.path, "format": DELIVERY_FORMAT})})
    with pytest.raises(ConfigError, match="runs in paper mode only"):
        A.build_source(forged, RuntimeStore(tmp_path / "forged.sqlite3"))


@pytest.mark.parametrize("first", ["an event line", "a POST line"])
def test_the_posts_format_pointed_at_a_delivery_file_is_refused_at_every_poll(tmp_path, handoff,
                                                                               first):
    """(d) of the review of 1a02580: a config that names the delivery file but not its format
    (``format = "posts"``, the default) reads NOTHING of it: a delivery line is not a post of the
    owner's format (it carries the collector's own keys, ``kind``, ``author_verified``,
    ``window``, ``tool_version``, and lacks ``author_id``, ``verified_author`` and
    ``provenance``, and the post model forbids unknown keys); an event line is neither of that
    format's shapes. Every poll fails at line 1, the cursor stays, the error names the line and
    the exception's type only. With the service: the generic FAILURE:source alert after three."""
    if first == "a POST line":
        handoff = Handoff(tmp_path / "bare")  # no event line before the post
    handoff.append(entry(1), entry(2, published=T + timedelta(seconds=9)))
    store = RuntimeStore(tmp_path / "state" / "runtime.sqlite3")
    src = ReplayFileSource(handoff.path, store, private=True,
                           expected_author_id=AUTHOR)  # paper mode's posts-format source
    expected = ("unsupported record shape" if first == "an event line"
                else "replay file line 1 is not a valid post (ValidationError)")
    for _ in range(3):
        with pytest.raises(SourceError, match=re.escape(expected)):
            src.poll()
    assert src.cursor() == "0"
    raw = _raw(tmp_path, "paper", PAPER_MAPPING,
               source={"kind": "replay", "file": str(handoff.path)})
    config = parse_config(raw, base=tmp_path)
    built = A.build_source(config, RuntimeStore(tmp_path / "state2" / "runtime.sqlite3"))
    assert type(built) is ReplayFileSource and built.private  # what a paper session would run
    with pytest.raises(SourceError, match=re.escape(expected)):
        built.poll()


def test_the_collectors_tool_version_and_window_are_not_checked(tmp_path, handoff):
    """(d) of the review of 1a02580: the runtime reads neither ``tool_version`` nor ``window``
    (DLV3's choice, named in the approval: every field the runtime relies on is checked by its
    shape, kind and value, so a version string adds no check of its own, and pinning one would
    stop a session on a harmless collector update; the approval names the collector's tree, and
    the preflight prints the versions and windows the real file holds, as codes). The event
    lines' ``tool_version`` is journaled with them (C3)."""
    a = {**entry(1), "tool_version": "sp500-follow/9", "window": "OUT"}
    b = {**entry(2, published=T + timedelta(seconds=9)), "tool_version": "anything", "window": ""}
    handoff.append(event_line("START", at="a", test=False) | {"tool_version": "sp500-follow/9"},
                   a, b)
    src, store = source(tmp_path, handoff)
    assert [p.post_id for p in take(src)] == [a["post_id"], b["post_id"]]
    assert [e["fields"].get("tool_version") for e in collector_events(store)] == [
        "sp500-follow/1", "sp500-follow/9"]


def test_the_delivery_file_is_followed_live_never_compressed(tmp_path, handoff):
    """Paper mode's own lock refuses any compression first, with its code (the reviewed
    correction, F1); a source config built around the parser meets the format's own rule."""
    raw = _raw(tmp_path, "paper", PAPER_MAPPING,
               source={**handoff.source_table(), "compression": 10})
    with pytest.raises(ConfigError, match=PAPER_COMPRESSION_REFUSED):
        parse_config(raw, base=tmp_path)
    with pytest.raises(ValidationError, match="followed live: no compression"):
        ReplaySourceConfig(kind="replay", file=handoff.path, format=DELIVERY_FORMAT,
                           compression=10)


# ================================================================== no runtime write path in the collector's folder (C5)

WRITE_KEYS = [("paths", "state_dir", "state"), ("paths", "halt_file", "HALT"),
              ("notify", "log_file", "notifications.log"),
              ("notify", "alerts_file", "alerts.jsonl"),
              ("interpreter", "review_log_path", "review.jsonl")]


def with_path(raw: dict, table: str, key: str, value) -> dict:
    return {**raw, table: {**raw.get(table, {}), key: str(value)}}


@pytest.mark.parametrize(("table", "key", "name"), WRITE_KEYS)
@pytest.mark.parametrize("spelling", ["inside", "the folder itself", "through a symlink",
                                      "through ..", "another case"])
def test_a_runtime_write_path_in_the_delivery_files_folder_is_refused_at_config_time(
        tmp_path, handoff, table, key, name, spelling):
    """C5 (the review of 1a02580, F6): the runtime's state directory, its halt switch, its
    notification log and alerts file and the private review log may not lie in the folder of the
    collector's delivery file (the folder the owner's sealed review reads), however the path is
    spelled. Refused when the config is parsed, before anything is built, naming the key."""
    from tradingbot.runtime.config import DELIVERY_WRITE_PATH_REFUSED

    folder = handoff.folder
    if spelling == "inside":
        value = folder / "runtime" / name
    elif spelling == "the folder itself":
        value = folder if key == "state_dir" else folder / name
    elif spelling == "through a symlink":
        (tmp_path / "link").symlink_to(folder)
        value = tmp_path / "link" / name
    elif spelling == "through ..":
        value = folder.parent / "elsewhere" / ".." / folder.name / name
    else:
        alt = folder.parent / folder.name.upper()
        if not alt.exists():
            pytest.skip("this volume tells letter cases apart")
        value = alt / name
    raw = with_path(_raw(tmp_path, "paper", PAPER_MAPPING, source=handoff.source_table()),
                    table, key, value)
    with pytest.raises(ConfigError, match=f"^{DELIVERY_WRITE_PATH_REFUSED}: ") as refused:
        parse_config(raw, base=tmp_path)
    named = str(refused.value).split(": ", 1)[1].split(" lie(s) ", 1)[0].split(", ")
    # the notification log and alerts file follow a state directory moved there (their default)
    assert named == [f"{table}.{key}"] or (key == "state_dir" and named == [
        "paths.state_dir", "notify.log_file", "notify.alerts_file"])


def test_every_path_a_config_places_is_classified_and_every_written_one_refused(tmp_path,
                                                                                handoff):
    """Item 7 of the DLV6 brief (the runtime reviewer's reply_12, section 1): every path field of
    the runtime config's models is one the runtime only reads or one it writes, and every one it
    writes in a delivery session is refused in the delivery file's folder: at parse
    (``delivery_write_path_problem``; ``WRITE_KEYS`` above, every spelling), and the order
    config's own state directory as soon as that config is read (``build_broker``'s
    ``refuse_inside``: tests/test_dlv_shared.py). A new path field fails this test until it is
    classified. What the runtime writes under the state directory (its databases, the heartbeat,
    the operator queue, the paper binding's sent record and HALT switch, the notification log and
    alerts file by default) follows the state directory. The X source writes its token file, but
    paper mode reads a replay file only, so a delivery session never has one. The rule protects
    the delivery file's FOLDER, not the collector's whole private root (the runbook says so)."""
    import inspect
    import typing

    from pydantic import BaseModel

    import tradingbot.runtime.config as C

    classified = {
        "PathsConfig.state_dir": "written", "PathsConfig.halt_file": "written",
        "PathsConfig.mapping_file": "read", "ReplaySourceConfig.file": "read",
        "XTimelineSourceConfig.token_file": "written by the X source: never in paper mode",
        "XTimelineSourceConfig.client_file": "read", "InterpreterConfig.lexicon_path": "read",
        "InterpreterConfig.review_log_path": "written", "NotifyConfig.log_file": "written",
        "NotifyConfig.alerts_file": "written", "ShadowConfig.paper_config": "read",
        "PaperRuntimeConfig.order_config": "read (its own state_dir: refuse_inside)"}
    found = set()
    for name, cls in inspect.getmembers(C, inspect.isclass):
        if issubclass(cls, BaseModel) and cls.__module__ == C.__name__:
            found |= {f"{name}.{field}" for field, info in cls.model_fields.items()
                      if info.annotation is Path or Path in typing.get_args(info.annotation)}
    assert found == set(classified)
    tables = {"PathsConfig": "paths", "InterpreterConfig": "interpreter", "NotifyConfig": "notify"}
    written = {f"{table}.{key}" for table, key, _ in WRITE_KEYS}
    assert {f"{tables[k.split('.')[0]]}.{k.split('.')[1]}" for k, v in classified.items()
            if v == "written"} == written
    raw = _raw(tmp_path, "paper", PAPER_MAPPING, source=handoff.source_table())
    for table, key, name in WRITE_KEYS:  # every written path at once, in the folder
        raw = with_path(raw, table, key, handoff.folder / name)
    with pytest.raises(ConfigError) as refused:
        parse_config(raw, base=tmp_path)
    assert set(str(refused.value).split(": ", 1)[1].split(" lie(s) ", 1)[0].split(", ")) \
        == written


def test_paths_beside_the_delivery_files_folder_are_accepted(tmp_path, handoff):
    """Only the folder and what lies under it: a sibling whose name begins with the folder's
    name, the folder's parent, and the defaults under a state directory elsewhere are accepted."""
    sibling = handoff.folder.parent / (handoff.folder.name + "-runtime")
    raw = _raw(tmp_path, "paper", PAPER_MAPPING, source=handoff.source_table())
    raw = with_path(with_path(raw, "paths", "state_dir", sibling / "state"), "paths",
                    "halt_file", handoff.folder.parent / "HALT")
    config = parse_config(raw, base=tmp_path)
    assert config.notification_log.parent == sibling / "state"


def test_the_write_path_rule_is_the_delivery_formats_only(tmp_path):
    """The posts format (the owner's own replay file) and mock mode: a state directory beside
    the replay file is accepted, as before."""
    for mode in ("paper", "mock"):
        raw = _raw(tmp_path, mode, PAPER_MAPPING)
        raw = with_path(raw, "paths", "state_dir", tmp_path / "state-beside-the-replay-file")
        assert parse_config(raw, base=tmp_path).source.format == "posts"


def test_the_assembly_refuses_a_config_built_around_the_parser(tmp_path, handoff):
    from tradingbot.runtime.config import DELIVERY_WRITE_PATH_REFUSED

    config = parse_config(_raw(tmp_path, "paper", PAPER_MAPPING, source=handoff.source_table()),
                          base=tmp_path)
    forged = config.model_copy(update={"paths": config.paths.model_copy(
        update={"state_dir": handoff.folder / "state"})})
    with pytest.raises(ConfigError, match=f"{DELIVERY_WRITE_PATH_REFUSED}: paths.state_dir"):
        A.build_source(forged, RuntimeStore(tmp_path / "forged.sqlite3"))


def test_paper_mode_accepts_the_delivery_format_as_its_replay_file(tmp_path, handoff):
    config = parse_config(_raw(tmp_path, "paper", PAPER_MAPPING, source=handoff.source_table()),
                          base=tmp_path)
    assert (config.source.kind, config.source.format) == ("replay", DELIVERY_FORMAT)
    assert config.source.file == handoff.path


# ================================================================== the remedy (N1)

# AN INSTRUCTION TO CHANGE THE COLLECTOR'S FILE (the review of d68dd24, N1): a verb of change
# followed, within four words, by the file or a line of it; or a line or file said to be changed
# before the reading goes on. Putting the ORIGINAL file back (C2) is a restoration, not a change.
_CHANGE = r"(?:repair|remove|delete|edit|fix|rewrite|truncate|correct|modify|amend)"
FORBIDDEN = re.compile(
    rf"\b{_CHANGE}\b(?:\W+\w+){{0,4}}?\W+(?:line|lines|file|files)\b"
    r"|\b(?:is|are|be|been|was)\s+(?:repaired|removed|deleted|edited|fixed|rewritten|truncated"
    r"|corrected|modified|amended)\b", re.IGNORECASE)
RUNBOOK = Path(__file__).resolve().parents[1] / "docs" / "RUNTIME.md"
# The runbook's delivery sections: (first line's start, the start of the line after the section).
RUNBOOK_DELIVERY = [("**The collector's delivery file as the replay file**", "**The build record.**"),
                    ("**A session that follows the collector's delivery file**",
                     "**Liveness, for the whole session.**")]


def runbook_delivery_sections() -> list[str]:
    text = RUNBOOK.read_text(encoding="utf-8")
    out = []
    for first, after in RUNBOOK_DELIVERY:
        assert text.count(first) == 1 and text.count(after) == 1, (first, after)
        section = text[text.index(first):text.index(after)]
        assert len(section) > 1000  # never an empty scan
        out.append(" ".join(section.split()))
    return out


def delivery_messages(tmp_path: Path, monkeypatch) -> dict[str, str]:
    """EVERY plain-words message the delivery source names, each driven on its own invented file:
    a bad line of each kind with a sentence of its own, a file shortened, replaced or too large,
    a state without its prefix, an unexpected error, and each state of the collector; with the
    ``SourceError`` text of each stop."""
    from tradingbot.runtime import sources

    out: dict[str, str] = {}
    start = event_line("START", at="2026-12-09T14:59:30Z", test=False)

    def named(name: str, src) -> None:
        for key, (_, _, message) in src.alert_conditions().items():
            out[f"{name} [{key}]"] = message
        with pytest.raises(SourceError) as stop:
            src.poll()
        out[f"{name} [SourceError]"] = str(stop.value)

    def bad(name: str, raw: bytes) -> None:
        h = Handoff(tmp_path / name)
        h.append(start, entry(1))
        h.append_raw(raw)
        src, _ = source(tmp_path / name, h)
        take(src)
        named(name, src)

    bad("NOT_JSON", b'{"kind": "POST",\n')
    bad("UNKNOWN_KIND", b'{"kind":"READING"}\n')
    bad("NOT_A_BOOLEAN", canonical({**entry(2), "is_repost": 1}) + b"\n")
    bad("ID_TIME_MISMATCH", canonical(redated(2, id_at=T, published=T + timedelta(seconds=95)))
        + b"\n")
    bad("INVALID_FIELD", canonical({**entry(2), "text": ENTRY * 400}) + b"\n")
    bad("LINE_TOO_LONG", canonical({**entry(2), "pad": "x" * DELIVERY_MAX_LINE_BYTES}) + b"\n")
    for name, data in (("FILE_SHRUNK", lambda b: b""),
                       ("FILE_REWRITTEN", lambda b: b.replace(b'"revision":1', b'"revision":2'))):
        h = Handoff(tmp_path / name)
        h.append(start, entry(1))
        src, _ = source(tmp_path / name, h)
        take(src)
        rewrite(h, data(h.path.read_bytes()))
        with pytest.raises(SourceError):
            src.poll()
        named(name, src)
    h = Handoff(tmp_path / "STATE_WITHOUT_PREFIX")
    h.append(start, entry(1))
    src, store = source(tmp_path / "STATE_WITHOUT_PREFIX", h)
    store.put_source_state("sp500_delivery", {"next_line": 2}, T)
    with pytest.raises(SourceError):
        src.poll()
    named("STATE_WITHOUT_PREFIX", src)
    h = Handoff(tmp_path / "FILE_TOO_LARGE")
    h.append(start, entry(1))
    src, _ = source(tmp_path / "FILE_TOO_LARGE", h)
    with monkeypatch.context() as m:
        m.setattr(sources, "DELIVERY_MAX_FILE_BYTES", 10)
        with pytest.raises(SourceError):
            src.poll()
        named("FILE_TOO_LARGE", src)
    h = Handoff(tmp_path / "UNEXPECTED")
    h.append(start, entry(1))
    src, _ = source(tmp_path / "UNEXPECTED", h)

    def broken(*args, **kwargs):
        raise MemoryError

    with monkeypatch.context() as m:
        m.setattr(sources, "read_private_file", broken)
        with pytest.raises(SourceError):
            src.poll()
        named("UNEXPECTED", src)
    h = Handoff(tmp_path / "RESUMED")  # the resume notification
    h.append(start, entry(1))
    src, _ = source(tmp_path / "RESUMED", h)
    take(src)
    kept = h.path.read_bytes()
    rewrite(h, b"")
    with pytest.raises(SourceError):
        src.poll()
    rewrite(h, kept)
    take(src)
    for key, _, _, message in told(src):
        out[f"RESUMED [{key}]"] = message
    h = Handoff(tmp_path / "FILE_MISSING")  # N5
    h.append(start, entry(1))
    src, _ = source(tmp_path / "FILE_MISSING", h)
    take(src)
    h.path.unlink()
    with pytest.raises(SourceError):
        src.poll()
    named("FILE_MISSING", src)
    h = Handoff(tmp_path / "STOP_CHANGED")  # N4
    h.append(start, entry(1))
    h.append_raw(b"{\n")
    src, _ = source(tmp_path / "STOP_CHANGED", h)
    take(src)
    rewrite(h, b"")
    with pytest.raises(SourceError):
        src.poll()
    for key, _, _, message in told(src):
        out[f"STOP_CHANGED [{key}]"] = message
    h = Handoff(tmp_path / "SAME_ID_OTHER_CONTENT")  # (d)
    h.append(start, entry(1), {**entry(1), "text": EDIT})
    src, _ = source(tmp_path / "SAME_ID_OTHER_CONTENT", h)
    take(src)
    named("SAME_ID_OTHER_CONTENT", src)
    h = Handoff(tmp_path / "READ_PAST")  # F2: an ended test-mode run
    h.append(event_line("START", at="2026-12-09T14:59:30Z", test=True), entry(1),
             event_line("START", at="2026-12-09T15:00:30Z", test=False))
    src, _ = source(tmp_path / "READ_PAST", h)
    take(src)
    for key, _, _, message in told(src):
        out[f"READ_PAST [{key}]"] = message
    h = Handoff(tmp_path / "TEST_MODE_POST")  # N3
    h.append(event_line("START", at="2026-12-09T14:59:30Z", test=True), entry(1))
    src, _ = source(tmp_path / "TEST_MODE_POST", h)
    with pytest.raises(SourceError):
        src.poll()
    named("TEST_MODE_POST", src)
    h = Handoff(tmp_path / "TEST_MODE_REHEARSAL")
    h.append(event_line("START", at="2026-12-09T14:59:30Z", test=True), entry(1))
    src, _ = source(tmp_path / "TEST_MODE_REHEARSAL", h, rehearsal=True)
    take(src)
    for key, (_, _, message) in src.alert_conditions().items():
        out[f"TEST_MODE_REHEARSAL [{key}]"] = message
    for name, lines in (
            ("NO_START", []),
            ("STOPPED", [start, event_line("STOP", at="2026-12-09T15:02:00Z", code="MAX_POLLS")]),
            ("GAP", [start, event_line("GAP", code="RATE_LIMITED", at="2026-12-09T15:00:00Z",
                                       retry_after=60, **{"from": "2026-12-09T14:59:30Z"})]),
            ("TEST_MODE", [event_line("START", at="2026-12-09T14:59:30Z", test=True)])):
        h = Handoff(tmp_path / name)
        h.append(*lines)
        src, _ = source(tmp_path / name, h)
        take(src)
        for key, (_, _, message) in src.alert_conditions().items():
            out[f"{name} [{key}]"] = message
    return out


@pytest.mark.parametrize(("text", "forbidden"), [
    ("Repair or remove line 3 of the collector's file, or engage the HALT", True),  # before N1
    ("Nothing at or after the line is read until it is repaired.", True),  # the runbook before N1
    ("Edit the delivery file and start again.", True),
    ("delete line 7, then restart", True),
    ("Put the collector's original file back, or engage the HALT and end the session.", False),
    ("it was shortened, rotated or replaced (code FILE_REWRITTEN)", False),
    ("An edit is its own entry, as the collector writes it; the gateway holds it", False),
    ("Engage the HALT and end the session; leave the collector's file exactly as it is", False)])
def test_the_forbidden_instruction_is_recognised(text, forbidden):
    """The pattern the two scans below use, checked on the texts before N1 and on the remedies."""
    assert bool(FORBIDDEN.search(text)) is forbidden


def test_no_delivery_message_tells_the_owner_to_change_the_collectors_file(tmp_path,
                                                                           monkeypatch):
    """N1 (the review of d68dd24): the collector's file is the sealed review's input and the
    collector's own record. No alert, message or error of the delivery source tells the owner to
    repair, edit or remove anything in it: for a bad line the remedy is the HALT and the end of the
    session; C2's "put the collector's original file back" is a restoration and stays."""
    messages = delivery_messages(tmp_path, monkeypatch)
    assert len(messages) >= 31 and any(k.startswith("RESUMED [") for k in messages)
    assert any(k.startswith("STOP_CHANGED [") for k in messages)
    assert any(k.startswith("READ_PAST [") for k in messages)
    assert {k for k, m in messages.items() if FORBIDDEN.search(m)} == set()
    stops = {k: m for k, m in messages.items() if k.endswith("[DELIVERY:STOPPED]")}
    assert len(stops) == 14
    for key, message in stops.items():
        if key.startswith(("FILE_SHRUNK", "FILE_REWRITTEN", "FILE_MISSING")):
            assert "unless the file was changed by mistake: then put the collector's " \
                   "original file back instead" in message
        elif key.startswith("STATE_WITHOUT_PREFIX"):
            assert "new state directory" in message
        else:
            assert "end the session; leave the collector's file exactly as it is (it is the " \
                   "sealed review's input)" in message, key
        assert ENTRY not in message


# F1 (the review of 6c6dcdf, section 3): what every delivery message opens with.
ACTIONS = ("Engage the HALT and end the session", "Check the collector", "Start the collector",
           "End the session, and start the collector", "Nothing to do in a rehearsal",
           "Check the position and its exits in TWS", "Nothing was acted on")
BANNER = 240  # the characters of a message the macOS banner keeps (runtime.notify.MacOSNotifier)


def test_every_delivery_message_opens_with_the_action_and_names_the_file_after_the_banner(
        tmp_path, monkeypatch):
    """F1 (the review of 6c6dcdf, section 3): a pushed banner keeps a message's first 240
    characters, which were spent on "Line N of the delivery file /full/path/...". Every message
    the delivery source names (each stop, each state of the collector, each one-off notice) now
    OPENS with what the owner does, then the line and its code; the delivery file's path comes only
    after the first 240 characters (and is still named)."""
    messages = {k: m for k, m in delivery_messages(tmp_path, monkeypatch).items()
                if not k.endswith("[SourceError]")}
    assert len(messages) >= 21
    for key, message in messages.items():
        assert message.startswith(ACTIONS), key
        head = message[:BANNER]
        assert str(tmp_path) not in head and "delivery.jsonl" not in head, key
        assert message.index(str(tmp_path)) >= BANNER and message.endswith(
            "/private/delivery.jsonl."), key
        assert message.count(str(tmp_path)) == 1, key  # named once, at its end
    for key, text in delivery_messages(tmp_path / "again", monkeypatch).items():
        if key.endswith("[SourceError]"):  # what the generic SOURCE_FAILURE alert carries
            assert str(tmp_path) not in text, key


def test_the_runbooks_delivery_sections_never_tell_the_owner_to_change_the_collectors_file():
    for section in runbook_delivery_sections():
        assert FORBIDDEN.findall(section) == [], [
            section[max(0, m.start() - 80):m.end() + 40] for m in FORBIDDEN.finditer(section)]


@pytest.mark.parametrize("says", [
    # the remedy (N1)
    "engage the HALT and end the session. Leave the collector's file exactly as it is",
    "unless the file was changed by MISTAKE: then put the collector's original file back instead",
    # the paper Execution page
    ("shows a red \"Mapping file unreadable: ...\" where its coverage table would be. That is "
     "EXPECTED"),
    # the collector's updates
    "Never update the collector before or during a session unless this runtime was updated first",
    # the stop and what the owner does; the resume
    "When the source STOPS (the alert `DELIVERY_SOURCE_STOPPED`",
    "it is the same stop, not a second problem",
    "When reading resumes after a stop",
    # a crashed collector, and what the owner watches
    "A collector that crashes is NOT seen by the runtime",
    ("the owner watches the collector itself: its terminal, or its hourly `ALIVE` print, at the "
     "interval the approval states"),
    # the preflight, one runtime, the channels
    "scripts/dlv_preflight.py", "One runtime per delivery file",
    "for a pushed notification the config needs `macos = true`",
    # F5 (the review of 6c6dcdf, sections 4, 5, 6 and 9)
    "is a NEW stop, not the old one re-sent",
    "exactly one order config names the experiment",
    "`pgrep -fl scripts/run_service.py` prints nothing",
    "are the after-the-fact sign of a second runtime on the account",
    "the second opening was still refused, by the position cap (`POSITION_CAP`",
    # the owner's DECIDED 100: the collector's file for the one-share experiment only
    ("The collector's file is the source of the one-share experiment `paper-runtime-1` ONLY, one "
     "input per session"),
    ("the start is refused (`DELIVERY_FILE_ONE_SHARE_EXPERIMENT_ONLY`) at the first read of the "
     "order config, before anything is built or connected"),
    ("and `[paper] instructions = \"operator\"` is refused when it is parsed, before any "
     "connection"),
    # E (DLV5): the combination with the operator reader
    ("an operator config (`[paper] instructions = \"operator\"`) reads its lines through the "
     "operator reader and refuses every one"),
    # item 2 of DLV6 (the guard): the collector's file read only as declared
    "And it is read only as declared",
    ("is refused at start (`DELIVERY_FILE_NOT_DECLARED`, before anything is written) as soon as "
     "the file's first complete line is one of the collector's"),
    ("Before the start, the format: the runtime config's `[source]` says `format = "
     "\"sp500_delivery\"`"),
    # DLV8 (the runtime reviewer's round 3, section 4): quiet is judged at first sight, for good
    "One judged quiet is told ONCE (`EXIT_REFUSED_NOT_HELD`) and never re-sent",
    # DLV9: rewritten for the working opening (the delivery reviewer's 3(a))
    ("or of a family the mapping carries that the ledger did not hold when the refusal was "
     "classified (no opening of the bot's working then); a share of that family opened "
     "afterwards does not make it loud again"),
    # DLV7: the refusals the session cannot place stay loud (worded as DLV8)
    ("Where the session cannot place it so, the refusal keeps the common title and is re-sent on "
     "the schedule, never told once"),
    "a close that names no asset, none taken from an earlier clause, is one",
    "SPX and SPY for the one-share experiment",
    ("if a carried family's traded or reference symbol cannot be read, every asset placed in no "
     "family counts so"),
    # DLV8 (the delivery reviewer's new sentence, exact to the interpreter's reading of a name)
    ("A name read as the asset that the mapping does not carry, even a ticker glued to its name "
     "($SPXW, $SPXL), is not one of them: a close of the held share written so is told once as "
     "not held"),
    ("Glued to digits (SPX500) or without its dollar sign (SPXW), a name is not read as an asset "
     "at all: such a close names no asset and is re-sent"),
    "While a share is held, read every `EXIT_REFUSED_NOT_HELD`",
    # DLV11 (the delivery reviewer's reply 5, section 5): the delivery file's order
    ("Posts are handled in the delivery file's order, not by their publication time: a close "
     "handled before the entry it closes is told once as not held, and the entry may then open "
     "the share. When a share is opened, read also the `EXIT_REFUSED_NOT_HELD` notices received "
     "just before it."),
    # DLV8, the second commit: R1 and the carried families' names only
    ("when it was placed in a family the mapping carries while a share the ledger holds has "
     "mapping terms that are missing or cannot be read"),
    "or returns to the class it had",
    "its aliases, those the private lexicon files under it included",
    # DLV9: the opening that may still fill; the asset a close takes from an earlier clause
    ("when it was placed in a family the mapping carries while an opening or add the bot sent "
     "may still fill (written, sent with its outcome unknown, or working) or has filled without "
     "its share in the ledger yet (a fill not yet read by the bot, or read as its order's status "
     "before its execution is applied, included"),
    ("until none is left so: it is then classified from the ledger at that moment, the held "
     "family's title if the ledger then holds the family, told once if it does not (one "
     "classified before that opening began keeps its class)"),
    ("A close with no asset of its own takes the asset of the nearest earlier clause of the same "
     "post that names one (a position summary's own lines and, in a summary post, its commentary "
     "excepted), if any, and is judged by it")])
def test_the_runbook_says_what_the_owner_does_around_a_delivery_session(says):
    """The review of d68dd24 (section 8, documents): the runbook's delivery section keeps each of
    these, word for word (line breaks aside)."""
    assert " ".join(says.split()) in " ".join(runbook_delivery_sections())


# ================================================================== the collector's own shape


TOOLS = find_tools()


@pytest.mark.skipif(TOOLS is None, reason=NOT_NAMED)
def test_the_lines_written_here_have_the_collectors_own_shape():
    """``dlv_handoff.post_line`` has exactly the keys of the collector's ``post_line``, and every
    event kind the collector writes is known to the source: the journaled kinds are exactly the
    collector's, the heartbeat ``ALIVE`` (accepted early) aside, whether or not the collector
    writes it yet (read from its code; nothing is imported)."""
    tree = ast.parse((TOOLS / "collect.py").read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "post_line")
    ret = next(n for n in ast.walk(fn) if isinstance(n, ast.Return))
    keys = {k.value for k in ret.value.keys}
    mine = post_line("1", T, T, text="x")
    assert set(mine) == keys
    common = ast.parse((TOOLS / "sp500_common.py").read_text(encoding="utf-8"))
    kinds = next(n.value for n in ast.walk(common) if isinstance(n, ast.Assign)
                 and any(getattr(t, "id", None) == "EVENT_KINDS" for t in n.targets))
    from tradingbot.runtime.sources import DELIVERY_QUIET_KINDS

    collector_kinds = {e.value for e in kinds.elts}
    assert collector_kinds - DELIVERY_QUIET_KINDS == set(DELIVERY_EVENT_KINDS)
