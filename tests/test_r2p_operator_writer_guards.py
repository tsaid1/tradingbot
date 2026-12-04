"""The operator writer's guards before a multi-position session (brief OPW)."""
# The owner writes the instructions of an operator session himself with the one writer
# (scripts/paper_operator_line.py; runtime/operator_lines.py). These tests pin the writer's guards:
#
# A. A REPEATED INSTRUCTION: a text identical to an earlier instruction of the same file is refused
#    (nothing written), naming the earlier line's number and stamp, unless --again; the text can
#    come from standard input, so that it never enters the shell's history.
# B. NO LINE LOST SILENTLY (SHARED: the chain's format and the service's alert step): a file may
#    begin with the writer's first record (what it knew of the file it replaced: its last line and
#    the numbers of its unread instructions, or "unknown") and hold one acknowledgment record;
#    neither is an instruction. A file whose first record names unread lines is announced
#    (PAPER_OPERATOR_LINES_NEVER_READ, numbers only) every time the reader opens it, until it is
#    acknowledged. A file without records reads exactly as before; the posts and delivery formats
#    and mock and shadow modes never meet any of it.
#
# Invented texts only (the connection harness's own, tests/r2p_harness.py); no socket, no private
# file, no broker; the SDK-free tests need no broker SDK, the service's on the FAKE SDK session.
from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_r2p_operator_authored import (
    CLOSE_TEXT,
    ENTRY_TEXT,
    STOP_MOVE_TEXT,
    _paper,
    config_file,
    lines_of,
    new_source,
    read_all,
    writer,
)

from tradingbot.runtime import operator_lines as O
from tradingbot.runtime import paper as P


def _stamp(out) -> str:
    return json.loads(out.stdout.splitlines()[0])["published_at"]


# ================================================================== A. a repeated instruction


def test_a_repeated_instruction_is_refused_unless_it_is_meant(tmp_path):
    cfg = config_file(tmp_path)
    posts = tmp_path / "posts.jsonl"
    first = writer(cfg, ENTRY_TEXT)
    assert first.returncode == 0, first.stderr
    assert writer(cfg, STOP_MOVE_TEXT).returncode == 0
    before = posts.read_bytes()
    out = writer(cfg, ENTRY_TEXT)  # recalled from the shell's history
    assert out.returncode == 2 and out.stdout == ""
    assert out.stderr.startswith(
        f"nothing written: the same instruction as line 2, written at {_stamp(first)}: "
        "nothing written. An instruction written twice is acted on twice"), out.stderr
    assert "write it with --again" in out.stderr
    assert posts.read_bytes() == before  # the refusal changes nothing in the file
    meant = writer(cfg, ENTRY_TEXT, "--again")
    assert meant.returncode == 0, meant.stderr
    assert [ln.post.text for ln in lines_of(posts)[1:]] == [ENTRY_TEXT, STOP_MOVE_TEXT,
                                                          ENTRY_TEXT]
    again = writer(cfg, ENTRY_TEXT)
    assert again.returncode == 2
    assert (f"the same instruction as line 4, written at {_stamp(meant)} (and 1 earlier line(s) "
            "with the same text)") in again.stderr


def test_the_repeat_is_judged_in_the_same_file_by_the_exact_text(tmp_path):
    cfg = config_file(tmp_path)
    posts = tmp_path / "posts.jsonl"
    assert writer(cfg, CLOSE_TEXT).returncode == 0
    # another text passes; the rule is identity of the text as the chain records it, so a text
    # that differs by one character is not a repeat (stated as the guard's limit)
    assert writer(cfg, CLOSE_TEXT[:-1]).returncode == 0
    assert writer(cfg, CLOSE_TEXT).returncode == 2
    assert writer(cfg, "--new-file").returncode == 0
    assert writer(cfg, CLOSE_TEXT).returncode == 0  # a new file: no earlier line in it
    assert [ln.post.text for ln in lines_of(posts) if ln.post is not None] == [CLOSE_TEXT]


def test_the_instruction_can_come_from_standard_input_never_the_command_line(tmp_path):
    cfg = config_file(tmp_path)
    posts = tmp_path / "posts.jsonl"
    out = writer(cfg, input=ENTRY_TEXT + "\n")  # no text argument: read from standard input
    assert out.returncode == 0, out.stderr
    (_, line) = lines_of(posts)  # after the first record
    assert line.post.text == ENTRY_TEXT  # the final line end is not part of the text
    assert json.loads(out.stdout.splitlines()[0])["text"] == ENTRY_TEXT
    before = posts.read_bytes()
    out = writer(cfg, input=ENTRY_TEXT + "\n")
    assert out.returncode == 2 and "the same instruction as line 2" in out.stderr
    assert posts.read_bytes() == before
    assert writer(cfg, "--again", input=ENTRY_TEXT).returncode == 0
    for empty in ("", "\n", "   \n"):
        out = writer(cfg, input=empty)
        assert out.returncode == 2 and "an empty instruction" in out.stderr, (empty, out)
    assert len(lines_of(posts)) == 3


def test_again_goes_with_an_instruction_only(tmp_path):
    cfg = config_file(tmp_path)
    out = writer(cfg, "--new-file", "--again")
    assert out.returncode == 2 and "--again goes with an instruction only" in out.stderr
    assert not list(tmp_path.glob("posts.jsonl.*.kept"))


def test_the_guard_is_the_writers_and_the_reader_acts_on_every_admitted_line(tmp_path):
    # The function the script calls refuses; ``again`` admits. The chain's bare append and the
    # reader are unchanged: two lines with one text, however written, are two lines the reader
    # hands on (the runtime acts on both wherever its rules allow it).
    posts = tmp_path / "posts.jsonl"
    O.start_operator_file(posts, tmp_path / "rt.sqlite3")
    O.write_instruction(posts, CLOSE_TEXT)
    with pytest.raises(O.WriteRefused, match="^the same instruction as line 2, written at "):
        O.write_instruction(posts, CLOSE_TEXT)
    O.write_instruction(posts, CLOSE_TEXT, again=True)
    O.append_line(posts, CLOSE_TEXT)
    lines = lines_of(posts)[1:]  # after the first record
    assert [ln.post.text for ln in lines] == [CLOSE_TEXT] * 3
    assert [ln.number for ln in O.repeated(lines, CLOSE_TEXT)] == [2, 3, 4]
    assert O.chain_break(lines_of(posts)) is None
    src = new_source(posts, tmp_path / "rt.sqlite3")
    assert [verdict for _, verdict in read_all(src)] == [None, None, None]
    stamps = [ln.post.published_at for ln in lines]
    assert all(isinstance(s, datetime) for s in stamps) and stamps == sorted(stamps)


# ================================================================== B. the records, at read (SHARED)


def _record(file_id: str, seq: int, prev: str, kind: str, body: dict) -> bytes:
    return json.dumps({"operator_line": 1, "file": file_id, "seq": seq, "prev": prev,
                       kind: body}, separators=(",", ":")).encode("ascii")


def _first_record(unread, old_last_line: int, *, old_file: str | None = "cd" * 16,
                  at: datetime | None = None, file_id: str = "ef" * 16) -> bytes:
    at = at or datetime.now(UTC) - timedelta(seconds=1)
    return _record(file_id, 1, O.GENESIS, "new_file",
                   {"at": at.isoformat(), "old_file": old_file, "old_last_line": old_last_line,
                    "unread": unread})


def _acknowledgment(path, unread, at: datetime | None = None) -> bytes:
    last = lines_of(path)[-1]
    at = at or datetime.now(UTC) - timedelta(seconds=1)
    return _record(last.envelope["file"], last.number + 1, last.sha256, "acknowledged",
                   {"at": at.isoformat(), "unread": unread})


def _add(path, *raw_lines: bytes) -> None:
    with path.open("ab") as fh:
        for raw in raw_lines:
            fh.write(raw + b"\n")


def _started(tmp_path, unread, old_last_line=8, **kw):
    """A file as the writer starts it over an old one: its first record, then one instruction."""
    posts = tmp_path / "posts.jsonl"
    O.start_new_file(posts)  # the bare start: empty, private
    _add(posts, _first_record(unread, old_last_line, **kw))
    O.append_line(posts, ENTRY_TEXT)
    return posts


def test_a_record_is_never_an_instruction_and_the_chain_holds_through_it(tmp_path):
    posts = _started(tmp_path, [])
    lines = lines_of(posts)
    assert [(ln.record, ln.post is None, ln.defect) for ln in lines] == [
        ("new_file", True, None), (None, False, None)]
    assert lines[1].envelope["prev"] == lines[0].sha256 and O.chain_break(lines) is None
    src = new_source(posts, tmp_path / "rt.sqlite3")
    ((sid, verdict),) = read_all(src)  # the instruction only
    assert verdict is None and sid == lines[1].post.source_id and src.cursor() == "2"
    assert src.take_notices() == []  # nothing unread: nothing announced
    O.append_line(posts, CLOSE_TEXT)
    ((_, verdict),) = read_all(new_source(posts, tmp_path / "rt.sqlite3"))  # after a restart
    assert verdict is None


def test_lines_never_read_are_announced_every_time_the_file_is_opened_until_acknowledged(
        tmp_path):
    posts = _started(tmp_path, [7, 8])
    db = tmp_path / "rt.sqlite3"
    src = new_source(posts, db)
    assert [v for _, v in read_all(src)] == [None]  # the instruction acts as before
    ((event, detail),) = src.take_notices()
    assert event == O.LINES_NEVER_READ
    assert (detail["unread"], detail["old_last_line"], detail["old_file"]) == ([7, 8], 8, "cd" * 16)
    assert detail["file"] == "ef" * 16 and ENTRY_TEXT not in json.dumps(detail)
    read_all(src)
    assert src.take_notices() == []  # once per opening
    restarted = new_source(posts, db)  # the service started again: opened again
    read_all(restarted)
    assert [e for e, _ in restarted.take_notices()] == [O.LINES_NEVER_READ]
    _add(posts, _acknowledgment(posts, [7, 8]))
    after = new_source(posts, db)
    assert read_all(after) == []  # the acknowledgment is not an instruction
    ((event, detail),) = after.take_notices()
    assert (event, detail["line"], detail["unread"]) == (O.UNREAD_ACKNOWLEDGED, 3, [7, 8])
    again = new_source(posts, db)
    read_all(again)
    assert again.take_notices() == []  # acknowledged: silent at every later opening
    O.append_line(posts, CLOSE_TEXT)  # chains after the acknowledgment
    assert [v for _, v in read_all(again)] == [None] and again.cursor() == "4"


def test_a_reading_not_known_is_announced_the_same_way(tmp_path):
    posts = _started(tmp_path, O.UNKNOWN, old_last_line=5, old_file=None)
    src = new_source(posts, tmp_path / "rt.sqlite3")
    read_all(src)
    ((event, detail),) = src.take_notices()
    assert (event, detail["unread"], detail["old_last_line"]) == (O.LINES_NEVER_READ, "unknown", 5)


def test_at_the_switch_the_new_file_notice_carries_the_first_record(tmp_path):
    posts = tmp_path / "posts.jsonl"
    O.start_new_file(posts)
    O.append_line(posts, ENTRY_TEXT)
    O.append_line(posts, STOP_MOVE_TEXT)
    src = new_source(posts, tmp_path / "rt.sqlite3")
    read_all(src)
    old_id = lines_of(posts)[0].envelope["file"]
    O.append_line(posts, CLOSE_TEXT)  # line 3: written, never read
    O.start_new_file(posts)
    _add(posts, _first_record([3], 3, old_file=old_id))
    assert read_all(src) == []  # the record alone: a new file, nothing to hand on
    (new_file, never_read) = src.take_notices()
    assert new_file[0] == O.NEW_FILE and never_read[0] == O.LINES_NEVER_READ
    assert (new_file[1]["old_lines_read"], new_file[1]["old_last_line"],
            new_file[1]["old_unread"]) == (2, 3, [3])
    assert new_file[1]["old_file"] == old_id and never_read[1]["unread"] == [3]


def test_a_file_without_records_reads_exactly_as_before(tmp_path):
    # the old format: no first record, no acknowledgment; the new-file notice carries the same
    # fields as before (none added), and nothing is announced
    posts = tmp_path / "posts.jsonl"
    O.start_new_file(posts)
    O.append_line(posts, ENTRY_TEXT)
    src = new_source(posts, tmp_path / "rt.sqlite3")
    read_all(src)
    O.start_new_file(posts)
    O.append_line(posts, CLOSE_TEXT)
    assert [v for _, v in read_all(src)] == [None]
    ((event, detail),) = src.take_notices()
    assert event == O.NEW_FILE and set(detail) == {
        "file", "first", "inode", "old_file", "old_first", "old_inode", "old_head",
        "old_lines_read", "old_broken"}
    assert all(ln.record is None and ln.at is None for ln in lines_of(posts))


@pytest.mark.parametrize("case", ["a first record at line 2", "unread past the old file",
                                  "a time that is not UTC", "a field of its own",
                                  "an acknowledgment with nothing unread",
                                  "a second acknowledgment", "an acknowledgment of other lines",
                                  "an acknowledgment with no first record"])
def test_a_record_not_as_the_writer_writes_it_breaks_the_chain_there(tmp_path, case):
    posts = tmp_path / "posts.jsonl"
    O.start_new_file(posts)
    at = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    body = {"at": at, "old_file": None, "old_last_line": 8, "unread": [7, 8]}
    where = 1
    if case == "a first record at line 2":
        O.append_line(posts, ENTRY_TEXT)
        last = lines_of(posts)[0]
        _add(posts, _record(last.envelope["file"], 2, last.sha256, "new_file", body))
        where = 2
    elif case in ("unread past the old file", "a time that is not UTC", "a field of its own"):
        body = {"unread past the old file": {**body, "unread": [9]},
                "a time that is not UTC": {**body, "at": "2026-12-16T16:00:00+01:00"},
                "a field of its own": {**body, "note": "x"}}[case]
        _add(posts, _record("ef" * 16, 1, O.GENESIS, "new_file", body))
    else:
        unread = [] if case == "an acknowledgment with nothing unread" else [7, 8]
        if case == "an acknowledgment with no first record":
            O.append_line(posts, ENTRY_TEXT)
        else:
            _add(posts, _first_record(unread, 8))
        if case == "a second acknowledgment":
            _add(posts, _acknowledgment(posts, [7, 8]))
        _add(posts, _acknowledgment(posts, [7] if case.endswith("other lines") else [7, 8]))
        where = len(lines_of(posts))
    broken = O.chain_break(lines_of(posts))
    assert broken is not None and broken[0] == where, (case, broken)
    src = new_source(posts, tmp_path / "rt.sqlite3")
    read_all(src)
    assert O.CHAIN_BROKEN in [e for e, _ in src.take_notices()]


def test_the_posts_and_delivery_formats_and_mock_and_shadow_never_meet_the_records(tmp_path):
    # The records are the operator reader's alone: a replay file of posts (the delivery source
    # is one, with its own format) refuses such a line as any line that is not a post
    # (sources.py is unchanged); the service's alert step runs only in an operator session, one
    # call site under "if self.operator", and only paper mode can be one (mock and shadow refuse
    # the key: test_r2p_operator_authored.py::test_the_kind_is_refused_in_every_other_mode).
    import inspect

    from tradingbot.runtime import service as S
    from tradingbot.runtime.sources import DeliveryFileSource, ReplayFileSource, SourceError
    from tradingbot.runtime.store import RuntimeStore
    posts = tmp_path / "plain.jsonl"
    posts.write_bytes(_first_record([7], 8) + b"\n")
    os.chmod(posts, 0o600)
    plain = ReplayFileSource(posts, RuntimeStore(tmp_path / "rt.sqlite3"), private=True)
    with pytest.raises(SourceError, match="^unsupported record shape"):
        plain.poll()  # as for any JSON object that is not a post: unchanged
    assert issubclass(DeliveryFileSource, ReplayFileSource)
    assert not issubclass(DeliveryFileSource, O.OperatorLineSource)
    source = inspect.getsource(S.RuntimeService._poll_and_process_inner)
    assert "if self.operator:  # what the chain reader found" in source
    assert inspect.getsource(S).count("self._operator_notices()") == 1
    # the source offers the service neither of its source hooks: the operator's step alerts
    assert not hasattr(O.OperatorLineSource, "alert_conditions")
    assert sorted(n for n in vars(O.OperatorLineSource) if not n.startswith("_")) == [
        "commit", "poll", "take_notices", "verdict"]


def test_on_the_fake_the_service_alerts_unread_lines_at_every_start_until_acknowledged(
        tmp_path):
    H = _paper()
    from tradingbot.runtime import notify as N
    with H.PaperRun(tmp_path, instructions="operator") as run:
        _add(run.posts, _first_record([4, 5], 5, at=run.clock() - timedelta(seconds=1)))
        run.cycle()
        run.cycles(1)

        def alerts():
            return [m for k, _, m in run.notifier.sent if k == N.PAPER_OPERATOR_LINES_NEVER_READ]

        (message,) = alerts()
        assert "2 line(s) of the old operator file" in message and "line(s) 4, 5 of its 5" in message
        assert "--acknowledge-unread" in message
        assert "stays open and repeats on the session's schedule" in message
        journal = [e["detail"] for e in run.service.store.events()
                   if e["event"] == O.LINES_NEVER_READ]
        assert [d["unread"] for d in journal] == [[4, 5]]
        run.restart()
        run.cycle()
        assert len(alerts()) == 1  # alerted again at this start (a new notifier per start)
        _add(run.posts, _acknowledgment(run.posts, [4, 5], at=run.clock()))
        run.restart()
        run.cycle()
        run.cycles(1)
        assert alerts() == []
        assert [e["detail"]["line"] for e in run.service.store.events()
                if e["event"] == O.UNREAD_ACKNOWLEDGED] == [2]
        run.advance(1)
        run.write(H.ENTRY_TEXT)  # line 3: the owner's instruction acts as ever
        run.cycle()
        run.cycles(2)
        (d,) = run.decisions()
        assert (d["action"], d["status"]) == ("OPEN", "EXECUTED"), run.explain()
        assert P.OPERATOR_LINE_REFUSED not in [e["event"] for e in run.service.store.events()]


# ================================================================== B. --new-file, the writer


def _two_written_one_read(tmp_path):
    """Two instructions written with the writer; the session's store shows line 1 read only."""
    cfg = config_file(tmp_path)
    posts = tmp_path / "posts.jsonl"
    assert writer(cfg, ENTRY_TEXT).returncode == 0
    assert writer(cfg, CLOSE_TEXT).returncode == 0  # the close: not yet read by any cycle
    (tmp_path / "state").mkdir()
    src = new_source(posts, tmp_path / "state" / "runtime.sqlite3")
    (first, _) = src.poll()
    src.commit(first)
    return cfg, posts, src


def test_without_force_a_new_file_refuses_while_lines_are_unread(tmp_path):
    cfg, posts, _ = _two_written_one_read(tmp_path)
    before = posts.read_bytes()
    out = writer(cfg, "--new-file")
    assert out.returncode == 2 and out.stdout == ""
    assert ("nothing written: 1 line(s) of the current file are not yet read by the service "
            "(line(s) 3): nothing changed. Wait for its next cycle") in out.stderr
    assert posts.read_bytes() == before and not list(tmp_path.glob("posts.jsonl.*.kept"))


def test_with_force_the_new_file_records_the_unread_lines_and_the_writer_says_so(tmp_path):
    cfg, posts, src = _two_written_one_read(tmp_path)
    old = posts.read_bytes()
    old_id = lines_of(posts)[0].envelope["file"]
    out = writer(cfg, "--new-file", "--force")
    assert out.returncode == 0, out.stderr
    started = json.loads(out.stdout)
    assert (started["unread"], started["old_last_line"], started["old_file"]) == ([3], 3, old_id)
    assert ("new file started with --force: 1 line(s) of the old file were never read by the "
            "service and never will be: line(s) 3 of its 3") in out.stderr
    assert "--acknowledge-unread" in out.stderr and CLOSE_TEXT not in out.stderr + out.stdout
    assert Path(started["kept"]).read_bytes() == old
    (record,) = lines_of(posts)
    body = record.envelope["new_file"]
    assert (record.record, body["old_file"], body["old_last_line"], body["unread"]) == (
        "new_file", old_id, 3, [3])
    assert record.envelope["file"] == started["file"] != old_id
    # the reader, at its next poll: the new file, with the old file's unread line, announced
    assert read_all(src) == []
    (new_file, never_read) = src.take_notices()
    assert (new_file[0], new_file[1]["old_lines_read"], new_file[1]["old_unread"]) == (
        O.NEW_FILE, 2, [3])
    assert (never_read[0], never_read[1]["unread"]) == (O.LINES_NEVER_READ, [3])


def test_the_owner_acknowledges_the_unread_lines_once(tmp_path):
    cfg, posts, src = _two_written_one_read(tmp_path)
    assert writer(cfg, "--new-file", "--force").returncode == 0
    read_all(src)
    src.take_notices()
    out = writer(cfg, "--acknowledge-unread")
    assert out.returncode == 0, out.stderr
    done = json.loads(out.stdout)
    assert (done["seq"], done["acknowledged"]) == (2, [3])
    assert "the service no longer alerts the old file's unread lines" in out.stderr
    (_, ack) = lines_of(posts)
    assert ack.record == "acknowledged" and ack.envelope["acknowledged"]["unread"] == [3]
    reopened = new_source(posts, tmp_path / "state" / "runtime.sqlite3")
    assert read_all(reopened) == []
    assert [e for e, _ in reopened.take_notices()] == [O.UNREAD_ACKNOWLEDGED]
    again = writer(cfg, "--acknowledge-unread")
    assert again.returncode == 2 and "acknowledged already" in again.stderr
    assert writer(cfg, STOP_MOVE_TEXT).returncode == 0  # line 3, chained after it
    assert [ln.number for ln in lines_of(posts) if ln.post is not None] == [3]
    assert [v for _, v in read_all(reopened)] == [None]  # read: nothing unread now
    assert writer(cfg, "--new-file").returncode == 0
    nothing = writer(cfg, "--acknowledge-unread")
    assert nothing.returncode == 2 and "names no line of the old file as never read" in (
        nothing.stderr)
    assert writer(cfg, "--acknowledge-unread", "--again").returncode == 2


def test_with_no_runtime_store_the_record_says_unknown_and_the_writer_says_so(tmp_path):
    cfg = config_file(tmp_path)
    posts = tmp_path / "posts.jsonl"
    assert writer(cfg, ENTRY_TEXT).returncode == 0
    for force in ((), ("--force",)):
        out = writer(cfg, "--new-file", *force)
        assert out.returncode == 0, out.stderr
        if not force:
            assert json.loads(out.stdout)["unread"] == "unknown"
            assert (f"No runtime store at {tmp_path / 'state' / 'runtime.sqlite3'}: nothing can "
                    "say whether the old file's 2 line(s) were read; the new file records "
                    "\"unread: unknown\"") in out.stderr
            (record,) = lines_of(posts)
            assert record.envelope["new_file"]["unread"] == "unknown"
        else:  # the old file held only its first record: nothing to lose, known
            assert json.loads(out.stdout)["unread"] == []
            assert "new file started; no instruction of the old file is left unread" in (
                out.stderr)


def test_a_clean_new_file_records_nothing_unread_and_announces_nothing(tmp_path):
    cfg, _, src = _two_written_one_read(tmp_path)
    read_all(src)  # line 2 read too
    out = writer(cfg, "--new-file")
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout)["unread"] == []
    assert "no instruction of the old file is left unread (3 line(s))" in out.stderr
    read_all(src)
    ((event, detail),) = src.take_notices()
    assert event == O.NEW_FILE and detail["old_unread"] == [] and detail["old_lines_read"] == 3


def test_on_the_fake_a_close_dropped_by_a_forced_new_file_is_alerted_not_lost_silently(
        tmp_path):
    # The portfolio builder's hazard 2, inverted: the owner's close is written, then the file is
    # started anew with --force before a cycle read it. The close is never read and nothing of it
    # acts (the opening's exits stay), but the service now journals and alerts its line number at
    # the next cycle, without its text.
    H = _paper()
    from tradingbot.runtime import notify as N
    with H.PaperRun(tmp_path, instructions="operator") as run:
        run.cycle()
        run.advance(1)
        run.write(H.ENTRY_TEXT)
        run.cycle()
        run.cycles(2)
        (opening,) = run.decisions()
        assert opening["status"] == "EXECUTED", run.explain()
        run.advance(1)
        run.write(H.CLOSE_TEXT)  # line 2, not yet read
        started = O.start_operator_file(run.posts, run.config.runtime_db, force=True)
        assert started["unread"] == [2]
        run.cycles(1)
        assert len(run.decisions()) == 1  # the close never acted
        (message,) = [m for k, _, m in run.notifier.sent
                      if k == N.PAPER_OPERATOR_LINES_NEVER_READ]
        assert "line(s) 2 of its 2" in message and H.CLOSE_TEXT not in message
        events = [e["event"] for e in run.service.store.events()]
        assert O.NEW_FILE in events and O.LINES_NEVER_READ in events


# ================================================================== C. not the writer's own file


def _delivery_like(path: Path) -> bytes:
    """An invented file of another program in the place of the operator's: plain post records,
    as the S&P 500 collector's delivery file holds (invented values)."""
    from tradingbot.source_events import Provenance, SourcePost
    at = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
    rows = [SourcePost(source_id=str(7400 + i), post_id=str(7400 + i), revision=1,
                       author_id="4242", verified_author=True, text=CLOSE_TEXT,
                       text_complete=True, published_at=at, received_at=at,
                       provenance=Provenance.LIVE_API_USER_CONTEXT).model_dump_json()
            for i in range(2)]
    raw = ("\n".join(rows) + "\n").encode()
    path.write_bytes(raw)
    os.chmod(path, 0o600)
    return raw


@pytest.mark.parametrize("found", ["an empty file", "the collector's delivery file",
                                   "a first line still incomplete"])
def test_the_writer_refuses_a_file_that_is_not_its_own_chain(tmp_path, found):
    posts = tmp_path / "posts.jsonl"
    if found == "an empty file":
        raw, why = b"", ("is empty and was not started by this writer (every file the writer "
                         "starts holds its first record)")
        posts.write_bytes(raw)
        os.chmod(posts, 0o600)
    elif found == "the collector's delivery file":
        raw = _delivery_like(posts)
        why = "is not this writer's operator file: its first line is not a line the writer wrote"
    else:
        raw = b'{"operator_line":1,"file":'
        why = "holds no complete line: it is not shown to be this writer's file"
        posts.write_bytes(raw)
        os.chmod(posts, 0o600)
    cfg = config_file(tmp_path)  # the file exists: the config only names it
    for args in ((ENTRY_TEXT,), ("--new-file",), ("--acknowledge-unread",)):
        out = writer(cfg, *args)
        assert out.returncode == 2 and out.stdout == "", (args, out)
        assert f"{posts} {why}: nothing" in out.stderr, (args, out.stderr)
        assert "never another program's file (such as the S&P 500 collector's delivery file)" in (
            out.stderr)
        assert "--new-file --force" in out.stderr
        assert posts.read_bytes() == raw and not list(tmp_path.glob("posts.jsonl.*.kept"))
    out = writer(cfg, ENTRY_TEXT, input="")  # standard input changes nothing of it
    assert out.returncode == 2 and posts.read_bytes() == raw
    out = writer(cfg, "--new-file", "--force")  # only this moves it aside, untouched
    assert out.returncode == 0, out.stderr
    started = json.loads(out.stdout)
    assert Path(started["kept"]).read_bytes() == raw
    assert (started["old_file"], started["unread"]) == (None, [])  # not the writer's: no line lost
    assert writer(cfg, ENTRY_TEXT).returncode == 0  # the writer's own file now
    assert [ln.post.text for ln in lines_of(posts) if ln.post is not None] == [ENTRY_TEXT]


def test_the_writers_own_files_old_format_or_broken_are_its_own(tmp_path):
    # a file the writer wrote before first records existed (its first line an instruction) is the
    # writer's chain: appended to, started anew without --force; a broken file of the writer's is
    # refused as broken (the chain's word), and --new-file after the break needs no --force
    posts = tmp_path / "posts.jsonl"
    O.start_new_file(posts)
    O.append_line(posts, ENTRY_TEXT)  # the old format: no first record
    cfg = config_file(tmp_path)
    assert O.own_file_problem(posts.read_bytes()) is None
    assert writer(cfg, STOP_MOVE_TEXT).returncode == 0
    posts.write_bytes(posts.read_bytes().replace(b"We are", b"Wx are"))  # line 2 no longer chains
    out = writer(cfg, CLOSE_TEXT)
    assert out.returncode == 2 and f"{O.CHAIN_BROKEN}: line 2 does not chain" in out.stderr
    assert O.own_file_problem(posts.read_bytes()) is None
    out = writer(cfg, "--new-file")
    assert out.returncode == 0, out.stderr


def test_the_bare_append_is_unchanged_and_only_the_owners_writer_checks_the_file(tmp_path):
    # the chain's bare append (the connection harness's way of writing) still writes into an
    # empty file it did not start; the owner's writer, the acknowledgment and the new file check
    posts = tmp_path / "posts.jsonl"
    posts.write_bytes(b"")
    os.chmod(posts, 0o600)
    with pytest.raises(O.WriteRefused, match="is empty and was not started by this writer"):
        O.write_instruction(posts, ENTRY_TEXT)
    with pytest.raises(O.WriteRefused, match="is empty and was not started by this writer"):
        O.acknowledge_unread(posts)
    with pytest.raises(O.WriteRefused, match="nothing changed"):
        O.start_operator_file(posts, tmp_path / "rt.sqlite3")
    O.append_line(posts, ENTRY_TEXT)
    assert [ln.post.text for ln in lines_of(posts)] == [ENTRY_TEXT]


# ================================================================== D. the runbook


def test_the_runbook_states_the_guards_and_what_the_owner_does_after_each(tmp_path):
    # docs/RUNTIME.md, the operator session: each guard in plain words, with the words the writer
    # really prints, and the owner's step after each refusal or alert
    runbook = " ".join((Path(__file__).resolve().parents[1] / "docs" / "RUNTIME.md").read_text(
        encoding="utf-8").split())
    for phrase in (
            # A
            "The writer says \"the same instruction as line N, written at T\": nothing was written",
            "the same command with `--again`", "type the instruction at its prompt",
            "Never re-run an earlier writer command from the shell's history",
            # B
            ("`--new-file` refuses while the service's store shows a line not yet read, and "
             "names it: wait one cycle and run it again"),
            ("the service alerts `PAPER_OPERATOR_LINES_NEVER_READ` with their numbers at once "
             "(at each start, and when it switches to the file) and repeats it on the session's "
             "schedule until you acknowledge it"), "--acknowledge-unread", "\"unread: unknown\"",
            # C
            ("The writer says \"is not this writer's operator file\" or \"is empty and was "
             "not started by this writer\": nothing was written or changed"),
            "never point an operator config's `[source] file` at the collector's delivery file",
            ("start it anew with `--new-file --force`: the file found there is kept aside, "
             "untouched"),
            # OPW3: the second new file; the label's meaning
            ("A SECOND NEW FILE over those lines is refused while you have not acknowledged "
             "them"), "the writer says \"use --force\"",
            ("the journal shows its `PAPER_OPERATOR_LINES_NEVER_READ` rows and no "
             "`PAPER_OPERATOR_UNREAD_ACKNOWLEDGED`"),
            "the same text as line N, not that line N acted"):
        assert phrase in runbook, phrase
    # the writer prints those very words
    posts = tmp_path / "posts.jsonl"
    posts.write_bytes(b"")
    os.chmod(posts, 0o600)
    with pytest.raises(O.WriteRefused, match="is empty and was not started by this writer"):
        O.write_instruction(posts, CLOSE_TEXT)


# ================================================================== OPW2 1. one line per write


@pytest.mark.parametrize("how", ["two lines piped in", "an argument holding a line end",
                                 "an argument ending in a line end", "a carriage return",
                                 "a Unicode line separator"])
def test_a_text_holding_a_line_end_is_refused(tmp_path, how):
    # the runtime reviewer's reply 10, section 1: piped input is read whole, so two piped lines
    # would become ONE instruction; the owner's write refuses any text holding a line end, from
    # the argument, the prompt or a pipe (the one final line end of piped input removed first)
    cfg = config_file(tmp_path)
    posts = tmp_path / "posts.jsonl"
    before = posts.read_bytes()
    args, piped = {
        "two lines piped in": ((), f"{ENTRY_TEXT}\n{CLOSE_TEXT}\n"),
        "an argument holding a line end": ((f"{ENTRY_TEXT}\n{CLOSE_TEXT}",), None),
        "an argument ending in a line end": ((f"{CLOSE_TEXT}\n",), None),
        "a carriage return": ((), f"{ENTRY_TEXT}\r{CLOSE_TEXT}"),
        "a Unicode line separator": ((f"{ENTRY_TEXT} {CLOSE_TEXT}",), None)}[how]
    for again in ((), ("--again",)):  # --again changes nothing of it
        out = writer(cfg, *again, *args, **({"input": piped} if piped is not None else {}))
        assert out.returncode == 2 and out.stdout == "", (how, out)
        assert out.stderr.startswith(
            "nothing written: the instruction holds a line end (more than one line): nothing "
            "written. Write one instruction per write, on one line; two lines piped in at once "
            "are two instructions: write each by itself"), out.stderr
        assert posts.read_bytes() == before
    assert writer(cfg, input=CLOSE_TEXT + "\n").returncode == 0  # one line, its one line end
    assert writer(cfg, input=ENTRY_TEXT + "\r\n").returncode == 0  # a terminal's line end
    assert [ln.post.text for ln in lines_of(posts) if ln.post is not None] == [CLOSE_TEXT,
                                                                             ENTRY_TEXT]


def test_the_line_end_rule_is_the_owners_write_and_the_bare_append_is_unchanged(tmp_path):
    posts = tmp_path / "posts.jsonl"
    O.start_operator_file(posts, tmp_path / "rt.sqlite3")
    for text in (f"{ENTRY_TEXT}\n{CLOSE_TEXT}", f"{CLOSE_TEXT}\n", "a\x0bb", "a\x85b"):
        with pytest.raises(O.WriteRefused, match="^the instruction holds a line end"):
            O.write_instruction(posts, text, again=True)
    O.append_line(posts, f"{ENTRY_TEXT}\n{CLOSE_TEXT}")  # the harness's bare append: as before
    assert [ln.post.text for ln in lines_of(posts)[1:]] == [f"{ENTRY_TEXT}\n{CLOSE_TEXT}"]


# ================================================================== OPW2 2. a kept file put back


@pytest.mark.parametrize("put_back", ["within the 90 seconds", "after the 90 seconds"])
def test_on_the_fake_a_kept_file_put_back_after_the_switch_is_read_as_a_new_file(tmp_path,
                                                                                put_back):
    # The runtime reviewer's reply 10, section 2, the second behaviour change, on the writer's own
    # path: a file started by the writer (its first record), its opening decided; a close written
    # and the file started anew with --force before a cycle read it; the reader switches at its
    # first poll (the new file holds its record); then the kept file is put back. The reader takes
    # it for a new file and reads it from line 1: the opening already decided is a recorded
    # duplicate (by source id and revision), NOT acted on again; the close never read is decided
    # now, if still within 90 seconds of its stamp (acted on), or blocked as stale (nothing sent).
    H = _paper()
    with H.PaperRun(tmp_path, instructions="operator") as run:
        run.posts.unlink()
        O.start_operator_file(run.posts, run.config.runtime_db)  # as the runbook starts it
        run.cycle()
        run.advance(1)
        opening = run.write(H.ENTRY_TEXT)
        run.cycle()
        run.cycles(2)
        assert [(d["action"], d["status"]) for d in run.decisions()] == [("OPEN", "EXECUTED")], (
            run.explain())
        sent_for_opening = run.submissions()
        run.advance(1)
        close = run.write(H.CLOSE_TEXT)  # line 3: written, never read
        started = O.start_operator_file(run.posts, run.config.runtime_db, force=True)
        assert started["unread"] == [3]
        run.cycles(1)  # the reader's first poll: it switches to the new file
        assert [e["event"] for e in run.service.store.events()].count(O.NEW_FILE) == 1
        if put_back == "after the 90 seconds":
            run.advance(91)
        os.replace(started["kept"], run.posts)  # the kept file put back
        run._posted = True
        run.cycle()
        run.cycles(2)
        news = [e["detail"] for e in run.service.store.events() if e["event"] == O.NEW_FILE]
        assert len(news) == 2 and news[1]["file"] == opening["file"]  # read as a new file
        assert news[1]["old_file"] == started["file"]
        rows = [r for r in run.service.store.signals() if r["source_id"] == opening["source_id"]]
        assert [r["duplicate"] for r in rows] == [0, 1]  # recorded, by source id and revision
        actions = [(d["action"], d["status"]) for d in run.decisions()]
        # the duplicate's record names the opening's own order: nothing new was decided or sent
        refs = {d["order_ref"] for d in run.decisions() if d["action"] == "OPEN"}
        assert len(refs) == 1, run.explain()
        assert [ref for event, ref in run.journal() if event == "SUBMIT"].count(
            next(iter(refs))) == 1  # never acted on twice
        (closing,) = [r for r in run.service.store.signals() if r["source_id"] == close["source_id"]]
        assert closing["duplicate"] == 0
        if put_back == "within the 90 seconds":
            assert ("CLOSE", "EXECUTED") in actions, run.explain()
            assert run.submissions() == sent_for_opening + 1  # the close's one frame, only
        else:
            (blocked,) = [d for d in run.decisions() if d["action"] == "CLOSE"]
            assert blocked["status"] == "BLOCK" and "SOURCE_STALE_OR_FUTURE" in blocked["reasons"]
            assert run.submissions() == sent_for_opening  # nothing sent for it


# ================================================================== OPW2 3. a raised alert


def _never_read_alerts(run) -> list[tuple[str, str]]:
    from tradingbot.runtime import notify as N
    return [(title, message) for kind, title, message in run.notifier.sent
            if kind == N.PAPER_OPERATOR_LINES_NEVER_READ]


def _open_never_read(run) -> list[str]:
    from tradingbot.runtime.service import OPERATOR_NEVER_READ_PREFIX
    return [a["key"] for a in run.service.store.alerts(open_only=True)
            if a["key"].startswith(OPERATOR_NEVER_READ_PREFIX)]


def test_on_the_fake_lines_never_read_is_one_raised_alert_until_acknowledged(tmp_path):
    # the runtime reviewer's reply 10, section 3: keyed by file (one key), raised at the start,
    # re-sent on the session's schedule (here 60 s), resolved when the acknowledgment is read in
    # the same run; raised again at a restart while unacknowledged
    H = _paper()
    with H.PaperRun(tmp_path, instructions="operator") as run:
        run.service.alerter.realert_seconds = 60.0
        _add(run.posts, _first_record([4, 5], 5, at=run.clock() - timedelta(seconds=1)))
        run.cycle()
        assert [t for t, _ in _never_read_alerts(run)] == ["Operator lines never read"]
        assert _open_never_read(run) == [f"OPERATOR_LINES_NEVER_READ:{'ef' * 16}"]
        run.cycles(11)  # 55 s: within the schedule, nothing more
        assert len(_never_read_alerts(run)) == 1
        run.cycles(2)  # past 60 s: re-sent once
        assert [t for t, _ in _never_read_alerts(run)] == [
            "Operator lines never read", "Still open: Operator lines never read"]
        assert all("line(s) 4, 5 of its 5" in m for _, m in _never_read_alerts(run))
        run.restart()  # unacknowledged: raised again at this start, notified at once (the store
        run.service.alerter.realert_seconds = 60.0  # counts the alert's notifications, so its
        run.cycle()  # title says it is still open, as for every alert re-opened)
        assert [t for t, _ in _never_read_alerts(run)] == ["Still open: Operator lines never read"]
        assert len(_open_never_read(run)) == 1
        _add(run.posts, _acknowledgment(run.posts, [4, 5], at=run.clock()))
        run.cycle()  # the acknowledgment read: resolved in this run
        assert _open_never_read(run) == []
        run.cycles(14)  # 70 s on: never again
        assert len(_never_read_alerts(run)) == 1
        events = [e["event"] for e in run.service.store.events()]
        assert events.count(O.LINES_NEVER_READ) == 2  # the journal: one row per opening, as before
        assert events.count(O.UNREAD_ACKNOWLEDGED) == 1


@pytest.mark.parametrize("file", ["a first record naming nothing unread", "no first record"])
def test_on_the_fake_a_clean_file_raises_nothing(tmp_path, file):
    H = _paper()
    with H.PaperRun(tmp_path, instructions="operator") as run:
        run.service.alerter.realert_seconds = 60.0
        if file == "a first record naming nothing unread":
            _add(run.posts, _first_record([], 5, at=run.clock() - timedelta(seconds=1)))
        run.cycle()
        run.advance(1)
        run.write(H.ENTRY_TEXT)
        run.cycle()
        run.cycles(14)
        assert _never_read_alerts(run) == [] and _open_never_read(run) == []
        assert O.LINES_NEVER_READ not in [e["event"] for e in run.service.store.events()]
        (d,) = run.decisions()
        assert (d["action"], d["status"]) == ("OPEN", "EXECUTED"), run.explain()


# ================================================================== OPW2 5. a repeat labelled


def _repeats(notices) -> list[dict]:
    return [d for e, d in notices if e == O.REPEATED_INSTRUCTION]


def test_a_repeated_text_is_released_and_labelled_once_naming_the_latest_earlier_line(
        tmp_path):
    # the portfolio reviewer's reply 10, section 5, point 3: a line written with --again acts
    # twice and is labelled so in the journal. The reader derives it (the chain carries no mark
    # of --again): released as ever, noticed once with repeat_of = the LATEST earlier line with
    # that text (pinned); a different text, nothing; the bare append labelled the same way
    posts = tmp_path / "posts.jsonl"
    db = tmp_path / "rt.sqlite3"
    O.start_operator_file(posts, db)
    O.write_instruction(posts, ENTRY_TEXT)  # line 2
    O.write_instruction(posts, STOP_MOVE_TEXT)  # line 3
    O.write_instruction(posts, ENTRY_TEXT, again=True)  # line 4
    O.append_line(posts, ENTRY_TEXT)  # line 5: the bare append, a repeat all the same
    src = new_source(posts, db)
    assert [v for _, v in read_all(src)] == [None, None, None, None]  # all four released
    file_id = lines_of(posts)[0].envelope["file"]
    notices = src.take_notices()
    assert _repeats(notices) == [
        {"file": file_id, "line": 4, "repeat_of": 2, "earlier_lines": 1},
        {"file": file_id, "line": 5, "repeat_of": 4, "earlier_lines": 2}]
    assert ENTRY_TEXT not in json.dumps(notices)  # numbers, never the text
    O.write_instruction(posts, CLOSE_TEXT)  # line 6: another text
    assert [v for _, v in read_all(src)] == [None] and src.take_notices() == []


def test_a_repeat_is_labelled_once_across_a_restart(tmp_path):
    posts = tmp_path / "posts.jsonl"
    db = tmp_path / "rt.sqlite3"
    O.start_operator_file(posts, db)
    O.write_instruction(posts, CLOSE_TEXT)
    O.write_instruction(posts, CLOSE_TEXT, again=True)  # line 3
    src = new_source(posts, db)
    (first, second) = src.poll()  # released, line 3 noticed; nothing committed yet
    assert [d["line"] for d in _repeats(src.take_notices())] == [3]
    src.commit(first)  # the service stopped after line 2, before line 3 was committed
    restarted = new_source(posts, db)
    assert [p.source_id for p in restarted.poll()] == [second.source_id]  # released again
    assert restarted.take_notices() == []  # but not labelled a second time
    assert read_all(new_source(posts, db)) == [(second.source_id, None)]


def test_a_file_without_repeats_labels_nothing(tmp_path):
    posts = tmp_path / "posts.jsonl"
    O.start_operator_file(posts, tmp_path / "rt.sqlite3")
    for text in (ENTRY_TEXT, STOP_MOVE_TEXT, CLOSE_TEXT):
        O.write_instruction(posts, text)
    src = new_source(posts, tmp_path / "rt.sqlite3")
    assert [v for _, v in read_all(src)] == [None, None, None]
    assert src.take_notices() == []
    assert "repeats_noted" not in src.store.source_state("replay")["operator"]


def test_on_the_fake_a_line_written_with_again_is_decided_as_ever_and_labelled(tmp_path):
    # the label is the journal's only: the line written again is released and decided as any
    # new line, under the session's own rules (on paper-runtime-1, one opening per journal
    # decides a second opening; the portfolio's draft shows it acting twice), with no alert
    H = _paper()
    with H.PaperRun(tmp_path, instructions="operator") as run:
        run.posts.unlink()
        O.start_operator_file(run.posts, run.config.runtime_db)
        run.cycle()
        run.advance(1)
        first = run.write(H.ENTRY_TEXT)  # line 2
        run.cycle()
        run.cycles(2)
        assert [(d["action"], d["status"]) for d in run.decisions()] == [
            ("OPEN", "EXECUTED")], run.explain()
        run.advance(1)
        again = O.write_instruction(run.posts, H.ENTRY_TEXT, again=True)  # line 3, meant
        run._posted = True
        run.cycle()
        run.cycles(2)
        signals = {r["source_id"]: r for r in run.service.store.signals()}
        assert signals[first["source_id"]]["duplicate"] == 0
        assert signals[again["source_id"]]["duplicate"] == 0  # decided: a new line, as ever
        (label,) = [e["detail"] for e in run.service.store.events()
                    if e["event"] == O.REPEATED_INSTRUCTION]
        assert (label["line"], label["repeat_of"], label["file"]) == (3, 2, again["file"])
        assert H.ENTRY_TEXT not in json.dumps(label)
        assert O.REPEATED_INSTRUCTION not in [k for k, _, _ in run.notifier.sent]  # no alert
        run.restart()
        run.cycles(2)
        assert [e["event"] for e in run.service.store.events()].count(
            O.REPEATED_INSTRUCTION) == 1


# ================================================================== OPW3 1. the second new file


def _forced_over_line_3(tmp_path):
    """A file the writer started with --force over the old file's unread line 3 (its first record
    names [3]); the session's store has switched to it."""
    cfg, posts, src = _two_written_one_read(tmp_path)
    assert writer(cfg, "--new-file", "--force").returncode == 0
    read_all(src)
    src.take_notices()
    return cfg, posts, src


def test_a_second_new_file_is_refused_until_the_unread_lines_are_acknowledged(tmp_path):
    cfg, posts, _ = _forced_over_line_3(tmp_path)
    before = posts.read_bytes()
    out = writer(cfg, "--new-file")
    assert out.returncode == 2 and out.stdout == ""
    assert out.stderr == (
        "nothing written: acknowledge first (--acknowledge-unread), then start the new file: "
        "this file's first record names line(s) 3 of the file before it as never read, not "
        "acknowledged, and a new file now would end that alert without an acknowledgment: "
        "nothing changed\n")
    assert posts.read_bytes() == before and len(list(tmp_path.glob("posts.jsonl.*.kept"))) == 1
    assert writer(cfg, "--acknowledge-unread").returncode == 0
    out = writer(cfg, "--new-file")  # acknowledged: as before
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout)["ended_unacknowledged"] is None
    assert "WITHOUT an acknowledgment" not in out.stderr


def test_a_second_new_file_over_an_unknown_reading_is_refused_the_same_way(tmp_path):
    cfg = config_file(tmp_path)
    assert writer(cfg, ENTRY_TEXT).returncode == 0
    assert json.loads(writer(cfg, "--new-file").stdout)["unread"] == "unknown"  # no store
    out = writer(cfg, "--new-file")
    assert out.returncode == 2
    assert out.stderr.startswith(
        "nothing written: acknowledge first (--acknowledge-unread), then start the new file: "
        "this file's first record names the reading of the file before it as unknown, not "
        "acknowledged")


def test_two_refusals_at_once_are_said_in_one_message(tmp_path):
    cfg, _, _ = _forced_over_line_3(tmp_path)
    assert writer(cfg, STOP_MOVE_TEXT).returncode == 0  # line 2 of this file, not yet read
    out = writer(cfg, "--new-file")
    assert out.returncode == 2
    assert ("without an acknowledgment (and line(s) 2 of this file are not yet read by the "
            "service: after acknowledging, wait for its next cycle): nothing changed") in out.stderr


@pytest.mark.parametrize("where", ["in the file's own chain", "found by the reader only"])
def test_over_a_broken_file_only_force_starts_the_new_file(tmp_path, where):
    cfg, posts, src = _forced_over_line_3(tmp_path)
    assert writer(cfg, STOP_MOVE_TEXT).returncode == 0  # line 2
    if where == "in the file's own chain":
        _add(posts, b'{"not":"a line of the writer"}')  # line 3 breaks the chain
        broken_at = 3
    else:  # line 2 read by the reader, then edited in place: the file alone looks whole
        read_all(src)
        posts.write_bytes(posts.read_bytes().replace(b"Moving", b"Mxving"))
        read_all(src)
        assert src.store.source_state("replay")["operator"]["broken"]["line"] == 2
        broken_at = 2
    lines = lines_of(posts)
    first = lines[0]
    ack = _record(first.envelope["file"], len(lines) + 1, lines[-1].sha256, "acknowledged",
                  {"at": (datetime.now(UTC) - timedelta(seconds=1)).isoformat(), "unread": [3]})
    _add(posts, ack)  # an acknowledgment after the break: it does not count
    before = posts.read_bytes()
    out = writer(cfg, "--new-file")
    assert out.returncode == 2
    assert out.stderr == (
        f"nothing written: use --force: this file is broken at line {broken_at}, and its first "
        "record names line(s) 3 of the file before it as never read, not acknowledged before the "
        "break. An acknowledgment after a break does not count, so only --new-file --force starts "
        "the new file (that alert then ends without an acknowledgment; the journal keeps its "
        "rows): nothing changed\n")
    assert posts.read_bytes() == before
    out = writer(cfg, "--new-file", "--force")
    assert out.returncode == 0, out.stderr
    started = json.loads(out.stdout)
    assert started["ended_unacknowledged"] == [3]
    assert ("With --force, the alert of the lines never read that the old file's first record "
            "named (line(s) 3) ends now WITHOUT an acknowledgment: the journal keeps its rows and "
            "shows no acknowledgment") in out.stderr
    (record,) = lines_of(posts)  # the new record exactly as before: its key set unchanged
    assert set(record.envelope) == {"operator_line", "file", "seq", "prev", "new_file"}
    assert set(record.envelope["new_file"]) == {"at", "old_file", "old_last_line", "unread"}


def test_the_reader_and_the_writer_judge_the_acknowledgment_by_one_rule(tmp_path):
    # one function (valid_acknowledgment) for both: before any break it counts, after it not
    posts = _started(tmp_path, [7, 8])
    _add(posts, _acknowledgment(posts, [7, 8]))
    lines = lines_of(posts)
    assert O.valid_acknowledgment(lines, None).number == 3
    assert O.valid_acknowledgment(lines, 4).number == 3
    assert O.valid_acknowledgment(lines, 3) is None and O.valid_acknowledgment(lines, 2) is None
    assert O.unacknowledged_record(lines, tmp_path / "none.sqlite3") is None
    assert O.unacknowledged_record(lines[:2], tmp_path / "none.sqlite3") == ([7, 8], None)


def test_on_the_fake_a_forced_second_new_file_ends_the_alert_and_the_journal_keeps_its_rows(
        tmp_path):
    H = _paper()
    with H.PaperRun(tmp_path, instructions="operator") as run:
        run.posts.unlink()
        O.start_operator_file(run.posts, run.config.runtime_db)
        run.cycle()
        run.advance(1)
        run.write(H.ENTRY_TEXT)  # line 2
        run.cycle()
        run.cycles(2)
        run.advance(1)
        run.write(H.CLOSE_TEXT)  # line 3: never read
        O.start_operator_file(run.posts, run.config.runtime_db, force=True)
        run.cycles(1)
        assert len(_open_never_read(run)) == 1  # the alert of line 3
        with pytest.raises(O.WriteRefused, match="^acknowledge first"):
            O.start_operator_file(run.posts, run.config.runtime_db)
        second = O.start_operator_file(run.posts, run.config.runtime_db, force=True)
        assert second["ended_unacknowledged"] == [3]
        run.cycles(1)  # the reader switches to the second new file
        assert _open_never_read(run) == []  # the alert ends, WITHOUT an acknowledgment
        events = [e["event"] for e in run.service.store.events()]
        assert events.count(O.NEW_FILE) == 2 and events.count(O.LINES_NEVER_READ) == 1
        assert O.UNREAD_ACKNOWLEDGED not in events
