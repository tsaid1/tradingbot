"""THE COLLECTOR'S HANDOFF as paper mode's source (DECIDED 76, 78), SDK-free: every rule of
``runtime.sources.DeliveryFileSource`` and of its config, on INVENTED delivery lines written exactly
as the S&P 500 collector writes them (``tests/dlv_handoff.py``; the shape pinned against the
collector's own code when its folder is here). No socket, no private folder, invented data only.
The same rules through the paper runtime on the fake SDK session: ``tests/test_dlv_paper.py``."""
from __future__ import annotations

import ast
import json
import os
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


def source(tmp_path: Path, handoff: Handoff, store: RuntimeStore | None = None):
    store = store or RuntimeStore(tmp_path / "state" / "runtime.sqlite3")
    return DeliveryFileSource(handoff.path, store, expected_author_id=AUTHOR), store


def take(src) -> list:
    """One poll, every post committed in order (as the service does after processing each)."""
    posts = src.poll()
    for p in posts:
        src.commit(p)
    return posts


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
    assert f"Line 3 of the delivery file {handoff.path} is not a valid delivery line " \
           f"(NOT_A_BOOLEAN:{flag})" in message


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
    assert f"Line 3 of the delivery file {handoff.path} is not a valid delivery line ({code})." \
        in message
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
    assert f"code {code}" in message and "3 lines" in message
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
    assert f"Line 3 of the delivery file {handoff.path} is not a valid delivery line ({code})." \
        in message
    assert "Every valid post before it has been read; no post at or after line 3 is read" \
        in message
    assert "Repair or remove line 3" in message and "HALT" in message
    assert ("collector was updated" in message) == (code == "UNKNOWN_KIND")
    assert_plain_words(message, handoff)
    events = stopped(src, store)[1]
    assert events == [(DELIVERY_SOURCE_STOPPED, {"file": str(handoff.path), "code": code,
                                                 "line": 3})]


def test_a_repaired_line_is_read_and_the_reading_goes_on(tmp_path, handoff):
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
    raw = _raw(tmp_path, "paper", PAPER_MAPPING, source=handoff.source_table())
    config = parse_config(raw, base=tmp_path)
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


# ================================================================== the collector's own shape


TOOLS = find_tools()


@pytest.mark.skipif(TOOLS is None, reason=NOT_NAMED)
def test_the_lines_written_here_have_the_collectors_own_shape():
    """``dlv_handoff.post_line`` has exactly the keys of the collector's ``post_line`` and the
    source skips exactly the collector's event kinds (read from its code; nothing is imported)."""
    tree = ast.parse((TOOLS / "collect.py").read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "post_line")
    ret = next(n for n in ast.walk(fn) if isinstance(n, ast.Return))
    keys = {k.value for k in ret.value.keys}
    mine = post_line("1", T, T, text="x")
    assert set(mine) == keys
    common = ast.parse((TOOLS / "sp500_common.py").read_text(encoding="utf-8"))
    kinds = next(n.value for n in ast.walk(common) if isinstance(n, ast.Assign)
                 and any(getattr(t, "id", None) == "EVENT_KINDS" for t in n.targets))
    assert {e.value for e in kinds.elts} == set(DELIVERY_EVENT_KINDS)
