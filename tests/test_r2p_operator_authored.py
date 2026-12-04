"""Operator-authored instructions in paper mode (DECIDED 89 and 91): the rules and their tests."""
# The design note: orchestration/paper3/DESIGN_operator_authored_instructions.md. Invented data
# only; no socket, no private file, no broker; the instruction texts are the connection harness's
# own (tests/r2p_harness.py). The rules, each with its tests below:
#
# 1. IDENTITY: Provenance.OPERATOR_AUTHORED is a value of its own, neither paid nor live, and an
#    operator line names the owner as its author, never the publisher.
# 2. ONE KIND PER SESSION: [paper] instructions = "live" (the default, today's behaviour) or
#    "operator"; the lock admits exactly the session's kind; a state directory serves one kind.
# 3. THE TIMESTAMP IS THE WRITING: one writer (scripts/paper_operator_line.py) stamps each line
#    from the machine clock and chains it to the line before; at read the runtime refuses a line
#    whose two times differ, a revision other than 1, and a broken chain with every line after it.
# 4. THE 90 SECONDS: an operator line is decided at the clock's now, never as history; the existing
#    signal-age rule and the opening's send deadline count from its stamp.
# 5. KEPT APART: an operator session says "operator-authored: execution evidence, not publisher
#    evidence"; no review log; the coverage report skips its rows.
#
# The SDK-free tests need no broker SDK; the end-to-end ones run the runtime's own assembly in mode
# "paper" on the FAKE SDK session (tests/r2p_harness.py) and need the real ibapi. (The details are
# comments, not the module's docstring: tests/_decision_corpus.py reads every string literal of the
# test modules as a post, and the interpreter reads at most 25 actions in one post.)
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tradingbot.runtime import operator_lines as O
from tradingbot.runtime import paper as P
from tradingbot.runtime.store import RuntimeStore
from tradingbot.source_events import (
    OPERATOR_AUTHOR_ID,
    PAID_PROVENANCE,
    Provenance,
    SourcePost,
)

REPO = Path(__file__).resolve().parents[1]
ENV = {**os.environ, "PYTHONPATH": str(REPO / "src"), "PYTHONDONTWRITEBYTECODE": "1"}
WRITER = "scripts/paper_operator_line.py"
AT = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
# the connection harness's own instruction texts (tests/r2p_harness.py)
ENTRY_TEXT = "We are now long $SPX, 6800 now. Stop 6650. Target 6950."
STOP_MOVE_TEXT = "Moving our $SPX stop to 6700."
CLOSE_TEXT = "Closing our $SPX long."


def an_operator_post(text: str = CLOSE_TEXT, **update) -> SourcePost:
    """A post as the one writer writes it (its author the owner, both times the moment written)."""
    fields = {"source_id": "op-1", "post_id": "op-1", "revision": 1,
              "author_id": OPERATOR_AUTHOR_ID, "verified_author": True, "text": text,
              "text_complete": True, "published_at": AT, "received_at": AT,
              "provenance": Provenance.OPERATOR_AUTHORED}
    return SourcePost(**{**fields, **update})


# ================================================================== 1. identity, SDK-free


def test_the_operator_value_is_a_contract_of_its_own():
    """The versioned contract (``source_events``): the value's spelling, and that nothing which
    means "the publisher said it" applies to it: not paid content, not live (so never decided by
    the live path's ``is_live``), and its receipt is its publication (``available_at``)."""
    assert Provenance("OPERATOR_AUTHORED") is Provenance.OPERATOR_AUTHORED
    assert Provenance.OPERATOR_AUTHORED.value == "OPERATOR_AUTHORED"
    assert Provenance.OPERATOR_AUTHORED not in PAID_PROVENANCE
    assert PAID_PROVENANCE == {Provenance.LIVE_API_USER_CONTEXT,
                               Provenance.ARCHIVE_API_USER_CONTEXT}  # unchanged
    post = an_operator_post()
    assert not post.is_paid_content and not post.is_live
    assert post.available_at == post.published_at == post.received_at == AT
    # the four earlier values, unchanged
    assert [p.value for p in Provenance][:4] == ["LIVE_API_USER_CONTEXT",
                                                 "ARCHIVE_API_USER_CONTEXT", "MANUAL",
                                                 "SYNTHETIC"]
    # read back from a line as written
    assert SourcePost.model_validate_json(post.model_dump_json()) == post


def test_an_operator_line_names_the_owner_never_the_publisher():
    """What an operator line says about its AUTHOR: the owner (``OPERATOR_AUTHOR_ID``), which is
    not a number and so can never equal a publisher's X user id; the legacy demo shape calls its
    provider the operator, never the publisher's timeline."""
    assert not OPERATOR_AUTHOR_ID.isdigit()
    assert P.operator_identity_problem(an_operator_post()) is None
    for author in ("4242", "OPERATOR ", "operator", "publisher"):
        problem = P.operator_identity_problem(an_operator_post(author_id=author))
        assert problem.startswith(f"{P.OPERATOR_LINE_NOT_OWNERS}: author "), problem
    for update in ({"verified_author": False}, {"text_complete": False}, {"is_repost": True}):
        problem = P.operator_identity_problem(an_operator_post(**update))
        assert problem.startswith(f"{P.OPERATOR_LINE_NOT_OWNERS}: not as the writer writes it")
    legacy = an_operator_post().to_legacy_source_event()
    assert (legacy.source_type, legacy.provider) == ("manual_demo", "operator")


def test_the_config_author_of_a_live_source_can_never_be_the_operator():
    """The publisher's id in a live source's config is digits only: an operator line's author can
    never be mistaken for it, nor configured as it."""
    from pydantic import ValidationError

    from tradingbot.runtime.config import XTimelineSourceConfig
    with pytest.raises(ValidationError):
        XTimelineSourceConfig(kind="x_timeline", author_id=OPERATOR_AUTHOR_ID,
                              token_file="t.json", client_file="c.json")


# ================================================================== 2. one kind per session: the config


def _paper_raw(tmp_path, mode="paper", **paper):
    from test_r2p_locks import PAPER_MAPPING, _raw
    raw = _raw(tmp_path, mode, PAPER_MAPPING)
    if paper:
        raw.setdefault("paper", {"order_config": str(tmp_path / "paper_orders.toml")})
        raw["paper"].update(paper)
    return raw


@pytest.mark.parametrize("value", [None, "live", "operator"])
def test_a_paper_config_declares_one_kind_of_instruction_line(tmp_path, value):
    """``[paper] instructions``: "live" (the default when absent: today's behaviour) or
    "operator", one kind for the whole session."""
    from tradingbot.runtime.config import parse_config
    raw = _paper_raw(tmp_path) if value is None else _paper_raw(tmp_path, instructions=value)
    assert parse_config(raw, base=tmp_path).paper.instructions == (value or "live")


@pytest.mark.parametrize("value", ["both", "LIVE", "Operator", "", "operator,live", 1, True,
                                   ["live"]])
def test_any_other_kind_is_refused_with_its_own_code(tmp_path, value):
    from tradingbot.runtime.config import (
        PAPER_INSTRUCTIONS_REFUSED,
        ConfigError,
        parse_config,
    )
    with pytest.raises(ConfigError, match=f"^{PAPER_INSTRUCTIONS_REFUSED}: "):
        parse_config(_paper_raw(tmp_path, instructions=value), base=tmp_path)


@pytest.mark.parametrize("mode", ["mock", "shadow"])
def test_the_kind_is_refused_in_every_other_mode(tmp_path, mode):
    """Mock and shadow modes never take it: the [paper] table is paper mode's only."""
    from tradingbot.runtime.config import ConfigError, parse_config
    raw = _paper_raw(tmp_path, mode)
    raw["paper"] = {"order_config": str(tmp_path / "paper_orders.toml"),
                    "instructions": "operator"}
    if mode == "shadow":
        raw.update(shadow={"paper_config": "p.toml"})
        raw["source"]["compression"] = 1.0
    with pytest.raises(ConfigError, match="only accepted with mode = .paper."):
        parse_config(raw, base=tmp_path)


# ================================================================== 2. one kind per session: the lock


@pytest.mark.parametrize("kind", ["live", "operator"])
@pytest.mark.parametrize("provenance", list(Provenance), ids=[p.value for p in Provenance])
def test_the_lock_admits_exactly_the_sessions_kind(kind, provenance):
    """Each provenance in each kind of session: a live session acts only on a live line (the
    lock as before), an operator session only on an operator line; every other provenance is
    refused in both."""
    post = an_operator_post(provenance=provenance)
    problem = P.line_problem(post, kind)
    admitted = {"live": Provenance.LIVE_API_USER_CONTEXT,
                "operator": Provenance.OPERATOR_AUTHORED}[kind]
    if provenance is admitted:
        assert problem is None
    elif kind == "live":
        assert problem == f"{P.LINE_NOT_LIVE}: provenance {provenance.value}"
        assert P.line_problem(post) == problem  # the default is the live lock, as before
    else:
        assert problem == f"{P.LINE_NOT_OPERATOR}: provenance {provenance.value}"


def test_an_operator_line_passes_only_with_its_chain_and_its_own_rules():
    post = an_operator_post()
    assert P.line_problem(post, "operator", None) is None
    assert P.line_problem(post, "operator", "PAPER_OPERATOR_CHAIN_BROKEN: x") == (
        "PAPER_OPERATOR_CHAIN_BROKEN: x")
    late = an_operator_post(received_at=AT + timedelta(seconds=2))
    assert P.line_problem(late, "operator").startswith(P.OPERATOR_TIMES_DIFFER)
    assert P.line_problem(post, "both").startswith(P.LINE_NOT_OPERATOR)  # unknown: fail closed


def test_an_operator_session_reads_through_the_chain_reader_and_a_live_one_never_does(tmp_path):
    from tradingbot.runtime.sources import ReplayFileSource
    store = RuntimeStore(tmp_path / "rt.sqlite3")
    O.start_new_file(tmp_path / "posts.jsonl")
    chain = O.OperatorLineSource(tmp_path / "posts.jsonl", store)
    plain = ReplayFileSource(tmp_path / "posts.jsonl", store, private=True)
    kw = {"broker": None, "allow_what_if_mapping": False, "allow_candidate_lexicon": False}
    for source, kind in ((plain, "operator"), (chain, "live"), (chain, None)):
        extra = {} if kind is None else {"instructions": kind}
        assert "operator line reader" in P.service_problem(source=source, **kw, **extra)


def _paper():
    pytest.importorskip("ibapi")
    import r2p_harness
    return r2p_harness


def operator_refusals(run) -> list[dict]:
    return [e["detail"] for e in run.service.store.events()
            if e["event"] == P.OPERATOR_LINE_REFUSED]


@pytest.mark.parametrize("provenance", [p for p in Provenance
                                        if p is not Provenance.OPERATOR_AUTHORED],
                         ids=[p.value for p in Provenance if p is not Provenance.OPERATOR_AUTHORED])
def test_an_operator_session_refuses_every_other_kind_and_acts_on_the_owners_line(
        tmp_path, provenance):
    """On the fake: a line of any other provenance, even at an unbroken place of the chain, is
    refused before anything acts on it (journaled with its reason, alerted once, no decision, no
    frame, no quote read, the book untouched, consumed); the owner's line written next with the
    one writer is decided and EXECUTED, its frames the live opening's."""
    H = _paper()
    with H.PaperRun(tmp_path, instructions="operator") as run:
        run.cycle()
        run.advance(1)
        reads = len(run.broker.quote_reports)
        author = OPERATOR_AUTHOR_ID if provenance is not Provenance.LIVE_API_USER_CONTEXT \
            else "4242"
        forge(run.posts, provenance=provenance, author_id=author, text=H.ENTRY_TEXT,
              published_at=run.clock(), received_at=run.clock())
        run.cycle()
        run.cycles(1)
        (event,) = operator_refusals(run)
        assert event["reason"] == f"{P.LINE_NOT_OPERATOR}: provenance {provenance.value}"
        assert H.ENTRY_TEXT not in json.dumps(event)
        alerts = [m for k, _, m in run.notifier.sent if k == P.OPERATOR_LINE_REFUSED]
        assert len(alerts) == 1 and H.ENTRY_TEXT not in alerts[0]
        assert run.decisions() == [] and run.frames() == [] and run.submissions() == 0
        assert len(run.broker.quote_reports) == reads and run.service.source.cursor() == "1"
        assert run.service.interpreter.context.ideas == {}
        run.write(H.ENTRY_TEXT)
        run.cycle()
        run.cycles(2)
        (d,) = run.decisions()
        assert (d["action"], d["status"]) == ("OPEN", "EXECUTED"), run.explain()
        entry, stop, target = run.frames()
        assert (entry["action"], entry["quantity"], entry["type"]) == ("BUY", "1", "LMT")
        assert [f["conditions"][0]["level"] for f in (stop, target)] == [6650.0, 6950.0]
        assert run.protection() == ["CONFIRMED"] and len(operator_refusals(run)) == 1


def test_a_live_session_never_acts_on_an_operator_line(tmp_path):
    """A live session (the default) refuses an OPERATOR_AUTHORED line by its lock, as before
    (PAPER_REPLAY_LINE_NOT_LIVE), and a line in the writer's format is not a post it can read:
    its source stops there (nothing after it read, nothing acted on; the source's failure is
    journaled and alerted), as for any record it cannot read."""
    H = _paper()
    with H.PaperRun(tmp_path) as run:
        assert not run.service.operator
        run.cycle()
        run.advance(1)
        bare = an_operator_post(text=H.ENTRY_TEXT, source_id="op-9", post_id="op-9",
                                published_at=run.clock(), received_at=run.clock())
        with run.posts.open("a", encoding="utf-8") as fh:
            fh.write(bare.model_dump_json() + "\n")
        run.cycle()
        events = [e["detail"] for e in run.service.store.events()
                  if e["event"] == P.LINE_NOT_LIVE]
        assert [e["reason"] for e in events] == [
            f"{P.LINE_NOT_LIVE}: provenance OPERATOR_AUTHORED"]
        scratch = tmp_path / "scratch.jsonl"  # a line in the writer's format, copied in by hand
        O.start_new_file(scratch)
        O.append_line(scratch, H.ENTRY_TEXT)
        with run.posts.open("ab") as fh:
            fh.write(scratch.read_bytes())
        run.post(H.ENTRY_TEXT)  # a live line after it: never read
        run.cycle()
        run.cycles(2)
        assert run.decisions() == [] and run.frames() == [] and run.submissions() == 0
        assert run.service.source.cursor() == "1"
        failures = [e for e in run.service.store.events() if e["event"] == "SOURCE_FAILURE"]
        assert failures and "unsupported record shape" in failures[-1]["detail"]["error"]


def test_the_session_inputs_and_start_event_name_the_kind(tmp_path):
    """An operator session's inputs and its start event name its kind (an approval can name
    it); a live session's are exactly as before."""
    H = _paper()
    with H.PaperRun(tmp_path / "live") as live:
        events = {e["event"]: e["detail"] for e in live.service.store.events()}
        assert set(live.service.paper_inputs) == {
            "experiment", "runtime_config_sha256", "lexicon_sha256", "replay_file_sha256",
            "mapping_sha256"}
        assert events["PAPER_SESSION_INPUTS"] == live.service.paper_inputs
        assert "instructions" not in events["SERVICE_START"]
    with H.PaperRun(tmp_path / "op", instructions="operator") as op:
        events = {e["event"]: e["detail"] for e in op.service.store.events()}
        assert op.service.paper_inputs["instructions"] == "operator"
        assert events["PAPER_SESSION_INPUTS"]["instructions"] == "operator"
        assert events["SERVICE_START"]["instructions"] == "operator"
        assert isinstance(op.service.source, O.OperatorLineSource)


@pytest.mark.parametrize("first", ["live", "operator"])
def test_a_state_directory_serves_one_kind(tmp_path, first):
    """The interpreter's book, the cursor and the journal of one kind never serve the other: a
    state directory a session of one kind used is refused to a session of the other."""
    H = _paper()
    from tradingbot.runtime.config import ConfigError, parse_config
    other = {"live": "operator", "operator": "live"}[first]
    with H.PaperRun(tmp_path, instructions=first) as run:
        run.cycle()
        run.service.close()
        run.service = None
        sessions = len(run.sessions)
        raw = {**run.raw, "paper": {**run.raw["paper"], "instructions": other}}
        run.config = parse_config(raw, base=run.root)
        with pytest.raises(ConfigError, match="give a session of .* lines its own"):
            run.start_service()
        assert run.service is None and len(run.sessions) == sessions
        run.config = parse_config({**run.raw, "paper": {**run.raw["paper"],
                                                        "instructions": first}}, base=run.root)
        run.start_service()  # the same kind again: as before
        run.cycle()


# ================================================================== 3. the one writer and the chain
# (SDK-free: the writer as the owner runs it, the reader as the session's source reads)



def config_file(tmp_path: Path, instructions: str | None = "operator", mode: str = "paper") -> Path:
    """An INVENTED paper runtime config (its order config is never read by the writer)."""
    from runtime_harness import required_toml
    posts = tmp_path / "posts.jsonl"
    if not posts.exists():  # the session's file as the writer starts it: its first record only
        O.start_operator_file(posts, tmp_path / "state" / "runtime.sqlite3")
    table = ""
    if mode == "paper":
        table = f'[paper]\norder_config = "{tmp_path / "paper_orders.toml"}"\n' + (
            f'instructions = "{instructions}"\n' if instructions is not None else "")
    p = tmp_path / "runtime.toml"
    p.write_text(
        f'mode = "{mode}"\n[paths]\nstate_dir = "state"\nhalt_file = "HALT"\n'
        f'mapping_file = "{REPO / "config" / "paper_runtime_1_sp500.toml"}"\n'
        f'[source]\nkind = "replay"\nfile = "{posts}"\n' + table + required_toml())
    return p


def writer(cfg: Path, *args: str, **kw) -> subprocess.CompletedProcess:
    """The writer exactly as the owner runs it."""
    return subprocess.run([sys.executable, WRITER, "--config", str(cfg), *args], check=False,
                          capture_output=True, text=True, env=ENV, cwd=REPO, timeout=60, **kw)


def lines_of(path: Path) -> list[O.Line]:
    return O.read_lines(path.read_bytes())


def forge(path: Path, **post_update) -> None:
    """A line in the writer's format with a VALID chain, but its post as given (not stamped by the
    writer): what only a hand-made line could be. Proves the lock's per-line checks."""
    lines = lines_of(path)
    last = lines[-1] if lines else None
    file_id = last.envelope["file"] if last else "ab" * 16
    seq, prev = (last.number + 1, last.sha256) if last else (1, O.GENESIS)
    now = datetime.now(UTC)
    post = {"source_id": f"op-{file_id}-{seq}", "post_id": f"op-{file_id}-{seq}", "revision": 1,
            "author_id": OPERATOR_AUTHOR_ID, "verified_author": True, "text": CLOSE_TEXT,
            "text_complete": True, "published_at": now, "received_at": now,
            "provenance": Provenance.OPERATOR_AUTHORED}
    post = SourcePost(**{**post, **post_update}).model_dump(mode="json")
    line = json.dumps({"operator_line": 1, "file": file_id, "seq": seq, "prev": prev,
                       "post": post}, separators=(",", ":"))
    with path.open("a", encoding="ascii") as fh:
        fh.write(line + "\n")


def new_source(path: Path, db: Path) -> O.OperatorLineSource:
    """The session's reader on its store (a new object: as after a restart)."""
    return O.OperatorLineSource(path, RuntimeStore(db))


def read_all(src: O.OperatorLineSource) -> list[tuple[str, str | None]]:
    """One poll, every line committed in order (as the service does): (source id, verdict)."""
    out = []
    for post in src.poll():
        out.append((post.source_id, src.verdict(post)))
        src.commit(post)
    return out


def test_the_writer_takes_no_time_and_stamps_both_times_from_the_machine_clock(tmp_path):
    """THE TIMESTAMP IS THE WRITING: the writer has no time argument (its function takes the path
    and the text only; the script refuses every time option and writes nothing); both times of the
    line are the machine clock's reading at the write, in UTC."""
    import inspect
    assert list(inspect.signature(O.append_line).parameters) == ["path", "text"]
    cfg = config_file(tmp_path)
    posts = tmp_path / "posts.jsonl"
    for option in ("--at", "--published-at", "--received-at", "--time", "--stamp"):
        out = writer(cfg, option, "2026-12-16T15:00:00+00:00", CLOSE_TEXT)
        assert out.returncode == 2 and "unrecognized arguments" in out.stderr, (option, out)
    out = writer(cfg, "--help")
    assert out.returncode == 0 and "NO time argument" in out.stdout
    assert "--at" not in out.stdout and "--published" not in out.stdout
    assert [ln.record for ln in lines_of(posts)] == ["new_file"]  # nothing written
    before = datetime.now(UTC)
    out = writer(cfg, CLOSE_TEXT)
    after = datetime.now(UTC)
    assert out.returncode == 0, out.stderr
    (_, line) = lines_of(posts)  # after the first record
    post = line.post
    assert before <= post.published_at == post.received_at <= after
    assert post.published_at.utcoffset() == timedelta(0)
    assert (post.provenance, post.author_id, post.revision, post.text) == (
        Provenance.OPERATOR_AUTHORED, OPERATOR_AUTHOR_ID, 1, CLOSE_TEXT)
    written = json.loads(out.stdout.splitlines()[0])
    assert (written["seq"], written["sha256"], written["text"]) == (2, line.sha256, CLOSE_TEXT)


def test_the_writer_appends_exactly_one_chained_line_with_one_write(tmp_path, monkeypatch):
    """Each line: ONE ``O_APPEND`` write of the whole line with its newline; a sequence number; the
    SHA-256 of the line before it (64 zeros for the first); the file's id on every line; the file
    stays the user's own, mode 0600."""
    posts = tmp_path / "posts.jsonl"
    O.start_new_file(posts)
    writes, real_write = [], os.write

    def counted(fd, data):
        writes.append(bytes(data))
        return real_write(fd, data)

    monkeypatch.setattr(O.os, "write", counted)
    for text in (ENTRY_TEXT, STOP_MOVE_TEXT, CLOSE_TEXT):
        O.append_line(posts, text)
    raw = posts.read_bytes()
    assert len(writes) == 3 and b"".join(writes) == raw
    assert all(w.endswith(b"\n") and w.count(b"\n") == 1 for w in writes)
    lines = lines_of(posts)
    assert [ln.envelope["seq"] for ln in lines] == [1, 2, 3]
    assert [ln.envelope["prev"] for ln in lines] == [O.GENESIS, lines[0].sha256, lines[1].sha256]
    assert len({ln.envelope["file"] for ln in lines}) == 1
    assert len({ln.post.source_id for ln in lines}) == 3
    assert O.chain_break(lines) is None
    assert os.stat(posts).st_mode & 0o777 == 0o600


def test_the_writer_refuses_a_file_that_is_not_the_owners_private_file(tmp_path):
    posts = tmp_path / "posts.jsonl"
    with pytest.raises(O.WriteRefused, match="does not exist"):
        O.append_line(posts, CLOSE_TEXT)
    O.start_new_file(posts)
    os.chmod(posts, 0o644)
    with pytest.raises(O.WriteRefused, match="mode 0600"):
        O.append_line(posts, CLOSE_TEXT)
    os.chmod(posts, 0o600)
    link = tmp_path / "link.jsonl"
    link.symlink_to(posts)
    with pytest.raises(O.WriteRefused, match="not a symlink"):
        O.append_line(link, CLOSE_TEXT)
    with pytest.raises(O.WriteRefused, match="empty instruction"):
        O.append_line(posts, "  ")
    assert posts.read_bytes() == b""


def test_two_writers_at_once_are_serialised_each_chaining_to_the_other(tmp_path):
    """Two writers at once: the writer holds an exclusive lock on the file while it reads the
    last line and appends. A writer started while another holds the lock waits (nothing
    written); once the lock is released it chains to whatever the other wrote. Two threads
    writing at once leave one unbroken chain."""
    cfg = config_file(tmp_path)
    posts = tmp_path / "posts.jsonl"
    O.append_line(posts, ENTRY_TEXT)
    holder = os.open(posts, os.O_RDONLY)
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        proc = subprocess.Popen([sys.executable, WRITER, "--config", str(cfg), STOP_MOVE_TEXT],
                                env=ENV, cwd=REPO, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        time.sleep(1.0)
        assert proc.poll() is None and len(lines_of(posts)) == 2  # waiting, nothing written
    finally:
        fcntl.flock(holder, fcntl.LOCK_UN)
        os.close(holder)
    _, err = proc.communicate(timeout=60)
    assert proc.returncode == 0, err
    errors = []

    def many(text: str) -> None:
        try:
            for _ in range(10):
                O.append_line(posts, text)
        except Exception as exc:  # noqa: BLE001 - collected for the assertion
            errors.append(exc)

    threads = [threading.Thread(target=many, args=(t,)) for t in (CLOSE_TEXT, STOP_MOVE_TEXT)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert errors == []
    lines = lines_of(posts)  # the first record, then 22 instructions
    assert len(lines) == 23 and O.chain_break(lines) is None
    assert [ln.envelope["seq"] for ln in lines] == list(range(1, 24))


def test_the_writer_refuses_a_broken_chain_and_an_incomplete_last_line(tmp_path):
    posts = tmp_path / "posts.jsonl"
    O.start_new_file(posts)
    O.append_line(posts, ENTRY_TEXT)
    O.append_line(posts, STOP_MOVE_TEXT)
    good = posts.read_bytes()
    posts.write_bytes(good.replace(b"Moving", b"Mxving"))  # line 2 edited
    O.append_line(posts, CLOSE_TEXT)  # the chain still holds: nothing after line 2 yet
    edited_first = good.replace(b"We are", b"Wx are")  # line 1 edited: line 2 no longer chains
    posts.write_bytes(edited_first)
    with pytest.raises(O.WriteRefused, match=f"^{O.CHAIN_BROKEN}: line 2 does not chain"):
        O.append_line(posts, CLOSE_TEXT)
    assert posts.read_bytes() == edited_first
    posts.write_bytes(good[:-5])  # a last line without its end
    with pytest.raises(O.WriteRefused, match="last line .* is incomplete"):
        O.append_line(posts, CLOSE_TEXT)
    assert posts.read_bytes() == good[:-5]


def test_the_writer_refuses_while_the_clock_reads_before_the_last_stamp(tmp_path, monkeypatch):
    """The clock stepping backwards between two lines: nothing written while the machine clock
    reads earlier than the last line's stamp; written once it has passed it."""
    posts = tmp_path / "posts.jsonl"
    O.start_new_file(posts)
    O.append_line(posts, ENTRY_TEXT)
    (first,) = lines_of(posts)
    real = O.datetime

    class SteppedBack(real):
        offset = timedelta(seconds=-10)

        @classmethod
        def now(cls, tz=None):
            return real.now(tz) + cls.offset

    monkeypatch.setattr(O, "datetime", SteppedBack)
    with pytest.raises(O.WriteRefused, match="clock reads .* earlier than the stamp of line 1"):
        O.append_line(posts, CLOSE_TEXT)
    assert len(lines_of(posts)) == 1
    SteppedBack.offset = timedelta(0)
    O.append_line(posts, CLOSE_TEXT)
    assert lines_of(posts)[1].post.published_at >= first.post.published_at


def test_a_new_file_keeps_the_old_one_as_evidence(tmp_path):
    """What the owner does after a chain break: ``--new-file``. The old file is kept, its bytes
    untouched, private, beside the new one; the new file is empty and private; its first line
    starts a new chain with a new file id."""
    cfg = config_file(tmp_path)
    posts = tmp_path / "posts.jsonl"
    assert writer(cfg, ENTRY_TEXT).returncode == 0
    assert writer(cfg, CLOSE_TEXT).returncode == 0
    old = posts.read_bytes()
    old_id = lines_of(posts)[0].envelope["file"]
    out = writer(cfg, "--new-file")
    assert out.returncode == 0, out.stderr
    kept = Path(json.loads(out.stdout)["kept"])
    assert kept.parent == posts.parent and kept.name.startswith("posts.jsonl.")
    assert kept.name.endswith(O.KEPT_SUFFIX)
    assert kept.read_bytes() == old and os.stat(kept).st_mode & 0o777 == 0o600
    # the new file holds one line, the writer's first record, no instruction (brief OPW, B)
    (record,) = lines_of(posts)
    assert record.record == "new_file" and record.post is None
    assert os.stat(posts).st_mode & 0o777 == 0o600
    assert writer(cfg, STOP_MOVE_TEXT).returncode == 0
    (record, line) = lines_of(posts)
    assert record.envelope["seq"] == 1 and record.envelope["prev"] == O.GENESIS
    assert line.envelope["seq"] == 2 and line.envelope["prev"] == record.sha256
    assert line.envelope["file"] == record.envelope["file"] != old_id


@pytest.mark.parametrize("config", ["a live paper session", "no instructions key", "mock mode"])
def test_the_writer_writes_only_for_an_operator_session(tmp_path, config):
    """One kind per session: the writer refuses a config that does not declare an operator
    session (a live session's file never receives an operator line from it)."""
    cfg = {"a live paper session": lambda: config_file(tmp_path, "live"),
           "no instructions key": lambda: config_file(tmp_path, None),
           "mock mode": lambda: config_file(tmp_path, mode="mock")}[config]()
    out = writer(cfg, CLOSE_TEXT)
    assert out.returncode == 2 and "instructions = \"operator\"" in out.stderr, out
    assert [ln.record for ln in lines_of(tmp_path / "posts.jsonl")] == ["new_file"]


# ------------------------------------------------------------------ the reader


def test_a_line_still_being_written_is_waited_for_never_judged(tmp_path):
    """The writer appends while the service reads: a last line without its newline is not yet
    written; it is not returned, not refused, not a chain break; once complete it is read."""
    posts = tmp_path / "posts.jsonl"
    O.start_new_file(posts)
    O.append_line(posts, ENTRY_TEXT)
    whole = posts.read_bytes()
    O.append_line(posts, CLOSE_TEXT)
    second = posts.read_bytes()[len(whole):]
    src = new_source(posts, tmp_path / "rt.sqlite3")
    for cut in (1, len(second) // 2, len(second) - 1):
        posts.write_bytes(whole + second[:cut])
        assert [sid for sid, _ in read_all(src)] in ([], [lines_of(posts)[0].post.source_id])
        assert src.take_notices() == []
    assert src.cursor() == "1"
    posts.write_bytes(whole + second)
    ((sid, verdict),) = read_all(src)
    assert verdict is None and sid.endswith("-2") and src.cursor() == "2"


def test_an_empty_file_reads_nothing(tmp_path):
    posts = tmp_path / "posts.jsonl"
    O.start_new_file(posts)
    src = new_source(posts, tmp_path / "rt.sqlite3")
    assert src.poll() == [] and src.take_notices() == [] and src.cursor() == "0"


def _three(tmp_path) -> tuple[Path, bytes, list[bytes]]:
    posts = tmp_path / "posts.jsonl"
    O.start_new_file(posts)
    for text in (ENTRY_TEXT, STOP_MOVE_TEXT, CLOSE_TEXT):
        O.append_line(posts, text)
    raw = posts.read_bytes()
    return posts, raw, raw.split(b"\n")[:3]


@pytest.mark.parametrize("change", ["edited", "inserted", "reordered", "removed", "not the writer's"])
def test_a_broken_chain_refuses_its_line_and_every_line_after_it(tmp_path, change):
    """A line edited, inserted, reordered or removed, or a line not written by the writer: that
    line and every later one are refused (none acted on), the break noticed once and kept; the
    lines before it are read."""
    posts, raw, (one, two, three) = _three(tmp_path)
    bare = an_operator_post(source_id="op-x", post_id="op-x").model_dump_json().encode()
    body, at = {
        "edited": ([one, two.replace(b"Moving", b"Mxving"), three], 3),
        "inserted": ([one, two, two, three], 3),
        "reordered": ([one, three, two], 2),
        "removed": ([one, three], 2),
        "not the writer's": ([one, bare, two, three], 2),
    }[change]
    posts.write_bytes(b"\n".join(body) + b"\n")
    src = new_source(posts, tmp_path / "rt.sqlite3")
    read = read_all(src)
    assert [v is None for _, v in read] == [True] * (at - 1) + [False] * (len(body) - at + 1)
    assert all(v.startswith(f"{O.CHAIN_BROKEN}: line {at} ") for _, v in read[at - 1:])
    (notice,) = src.take_notices()
    assert notice[0] == O.CHAIN_BROKEN and notice[1]["line"] == at
    posts.write_bytes(raw + b"")  # repaired by hand: still refused (until a new file)
    O.append_line(posts, CLOSE_TEXT) if change == "edited" else None
    assert all(v is not None and v.startswith(O.CHAIN_BROKEN) for _, v in read_all(src))
    assert src.take_notices() == []  # noticed once


def test_lines_already_read_and_then_changed_or_removed_break_the_chain(tmp_path):
    posts, _, (one, two, _) = _three(tmp_path)
    db = tmp_path / "rt.sqlite3"
    assert [v for _, v in read_all(new_source(posts, db))] == [None, None, None]
    posts.write_bytes(one + b"\n" + two + b"\n")  # line 3, already read, removed
    src = new_source(posts, db)
    assert read_all(src) == []
    (notice,) = src.take_notices()
    assert (notice[0], notice[1]["line"]) == (O.CHAIN_BROKEN, 3)
    assert "fewer than the 3 already read: lines were removed" in notice[1]["reason"]
    # written again in its place: the writer sees an unbroken chain of three lines, and the
    # reader a third line that is not the one it read; the next line is refused
    O.append_line(posts, CLOSE_TEXT)
    O.append_line(posts, CLOSE_TEXT)
    ((sid, verdict),) = read_all(src)
    assert sid.endswith("-4") and verdict.startswith(f"{O.CHAIN_BROKEN}: the file has 2 ")
    # a line read and then edited in place: found at once, without any new line
    (tmp_path / "second").mkdir()
    posts2, _, (one2, two2, three2) = _three(tmp_path / "second")
    src2 = new_source(posts2, tmp_path / "rt2.sqlite3")
    read_all(src2)
    posts2.write_bytes(b"\n".join([one2, two2, three2.replace(b"Closing", b"Clxsing")]) + b"\n")
    assert read_all(src2) == []
    (notice,) = src2.take_notices()
    assert notice[1]["reason"] == "line 3, already read, was changed after it was read"


def test_a_restart_in_the_middle_of_a_file_still_checks_the_chain(tmp_path):
    """A service restart in the middle of a file: the reader verifies the chain from line 1 at
    every poll, and compares the line before its cursor with the SHA-256 persisted with the cursor
    when that line was read. Unchanged: the next line is read as usual. A line read before the stop
    and edited while the service was stopped (its own chain fields intact, so the writer chains the
    next line to the edited bytes and sees nothing wrong): the next line is refused."""
    posts = tmp_path / "posts.jsonl"
    db = tmp_path / "rt.sqlite3"
    O.start_new_file(posts)
    O.append_line(posts, ENTRY_TEXT)
    O.append_line(posts, STOP_MOVE_TEXT)
    assert [v for _, v in read_all(new_source(posts, db))] == [None, None]
    # the service stops; a restart reads on, unchanged
    O.append_line(posts, CLOSE_TEXT)
    assert [v for _, v in read_all(new_source(posts, db))] == [None]
    # the service stops; line 3 (already read) is edited; the writer appends line 4 onto it
    posts.write_bytes(posts.read_bytes().replace(b"Closing", b"Clxsing"))
    O.append_line(posts, CLOSE_TEXT)
    assert O.chain_break(lines_of(posts)) is None  # the file alone looks whole
    src = new_source(posts, db)  # the restart
    ((sid, verdict),) = read_all(src)
    assert sid.endswith("-4")
    assert verdict.startswith(f"{O.CHAIN_BROKEN}: line 3, already read, was changed")
    (notice,) = src.take_notices()
    assert (notice[0], notice[1]["line"], notice[1]["lines_read"]) == (O.CHAIN_BROKEN, 3, 3)
    state = RuntimeStore(db).source_state("replay")
    assert state["operator"]["broken"]["line"] == 3  # persisted: a repair does not lift it


def test_a_new_file_after_a_break_is_read_from_its_first_line(tmp_path):
    posts, _, (one, _, three) = _three(tmp_path)
    src = new_source(posts, tmp_path / "rt.sqlite3")
    posts.write_bytes(b"\n".join([one, three]) + b"\n")
    read_all(src)
    old = src.store.source_state("replay")["operator"]
    assert [n for n, _ in src.take_notices()] == [O.CHAIN_BROKEN]
    kept = O.start_new_file(posts)
    assert read_all(src) == [] and src.take_notices() == []  # the empty new file: nothing yet
    O.append_line(posts, ENTRY_TEXT)
    ((sid, verdict),) = read_all(src)
    assert verdict is None and sid.endswith("-1") and src.cursor() == "1"
    (notice,) = src.take_notices()
    assert notice[0] == O.NEW_FILE
    assert (notice[1]["old_file"], notice[1]["old_broken"]["line"]) == (old["file"], 2)
    assert notice[1]["file"] == lines_of(posts)[0].envelope["file"] != old["file"]
    assert kept.read_bytes() == b"\n".join([one, three]) + b"\n"


def test_a_file_that_begins_with_a_live_line_is_refused_from_its_first_line(tmp_path):
    """A file that begins with a live line in an operator session: not a line of the writer, so
    the chain is broken at line 1; it and every later line are refused (and the writer refuses
    to append to that file) until a new file."""
    posts = tmp_path / "posts.jsonl"
    live = an_operator_post(source_id="7301", post_id="7301", author_id="4242",
                            provenance=Provenance.LIVE_API_USER_CONTEXT)
    posts.write_text(live.model_dump_json() + "\n")
    os.chmod(posts, 0o600)
    src = new_source(posts, tmp_path / "rt.sqlite3")
    ((sid, verdict),) = read_all(src)
    assert sid == "7301" and verdict.startswith(f"{O.CHAIN_BROKEN}: line 1 is not a line of")
    with pytest.raises(O.WriteRefused, match=O.CHAIN_BROKEN):
        O.append_line(posts, CLOSE_TEXT)


def _read_two(tmp_path) -> tuple[Path, O.OperatorLineSource]:
    posts = tmp_path / "posts.jsonl"
    O.start_new_file(posts)
    O.append_line(posts, ENTRY_TEXT)
    O.append_line(posts, STOP_MOVE_TEXT)
    src = new_source(posts, tmp_path / "rt.sqlite3")
    assert [v for _, v in read_all(src)] == [None, None]
    return posts, src


def test_a_clean_new_file_mid_session_raises_no_break(tmp_path):
    """Round 5, (c1): ``--new-file`` on a file read to its end and never broken. The poll before
    the owner's first new line sees an empty file at another inode: nothing read, NO break, no
    notice; with the first line the new file is noticed, its record carrying no break."""
    posts, src = _read_two(tmp_path)
    kept = O.start_new_file(posts)
    for _ in range(2):
        assert read_all(src) == [] and src.take_notices() == []
    assert src.store.source_state("replay")["operator"]["broken"] is None
    O.append_line(posts, CLOSE_TEXT)
    ((sid, verdict),) = read_all(src)
    assert verdict is None and sid.endswith("-1")
    ((event, detail),) = src.take_notices()
    assert event == O.NEW_FILE and detail["old_broken"] is None
    assert (detail["old_lines_read"], detail["old_inode"]) == (2, [os.stat(kept).st_dev,
                                                               os.stat(kept).st_ino])


def test_a_restart_between_a_new_file_and_its_first_line_raises_no_break(tmp_path):
    posts, _ = _read_two(tmp_path)
    O.start_new_file(posts)
    restarted = new_source(posts, tmp_path / "rt.sqlite3")  # the service stopped and started
    assert read_all(restarted) == [] and restarted.take_notices() == []
    O.append_line(posts, CLOSE_TEXT)
    ((_, verdict),) = read_all(restarted)
    ((event, detail),) = restarted.take_notices()
    assert verdict is None and event == O.NEW_FILE and detail["old_broken"] is None


@pytest.mark.parametrize("then", ["nothing", "the writer starts again in it"])
def test_a_truncation_of_the_same_file_still_breaks_and_alerts(tmp_path, then):
    """The same inode emptied in place is not a new file: lines were removed. The break is
    noticed once and kept; lines written into the same file afterwards (the writer sees an empty
    file and starts a new chain in it) are refused: only ``--new-file`` starts a new file."""
    posts, src = _read_two(tmp_path)
    inode = os.stat(posts).st_ino
    with posts.open("r+b") as fh:
        fh.truncate(0)
    assert os.stat(posts).st_ino == inode
    if then == "nothing":
        assert read_all(src) == []
        ((event, detail),) = src.take_notices()
        assert (event, detail["line"]) == (O.CHAIN_BROKEN, 1)
        assert detail["reason"].endswith("fewer than the 2 already read: lines were removed")
        return
    for text in (ENTRY_TEXT, STOP_MOVE_TEXT, CLOSE_TEXT):
        O.append_line(posts, text)
    ((sid, verdict),) = read_all(src)  # line 3: the first past the cursor
    assert sid.endswith("-3") and verdict.startswith(f"{O.CHAIN_BROKEN}: line 2, already read")
    ((event, detail),) = src.take_notices()
    assert event == O.CHAIN_BROKEN and O.NEW_FILE not in [n for n, _ in src.take_notices()]


def test_a_kept_file_put_back_is_the_same_file(tmp_path):
    """``--new-file``, then the kept file moved back to the path before any new line: it is the
    file read so far (its own inode again): nothing re-read, nothing broken, no notice; the next
    line the writer appends to it is read as its line 3."""
    posts, src = _read_two(tmp_path)
    kept = O.start_new_file(posts)
    assert read_all(src) == []
    os.replace(kept, posts)
    assert read_all(src) == [] and src.take_notices() == []
    O.append_line(posts, CLOSE_TEXT)
    ((sid, verdict),) = read_all(src)
    assert verdict is None and sid.endswith("-3") and src.take_notices() == []


def test_a_new_file_whose_first_line_is_not_the_writers_is_read_and_refused(tmp_path):
    """A new file (the old one moved aside) whose first line was written by other means: it is a
    new file all the same (its first line is not the first line read so far), read from line 1,
    and that line and every later one are refused; nothing is skipped silently."""
    posts, _, _ = _three(tmp_path)
    src = new_source(posts, tmp_path / "rt.sqlite3")
    assert [v for _, v in read_all(src)] == [None, None, None]
    O.start_new_file(posts)
    live = an_operator_post(source_id="7302", post_id="7302", author_id="4242",
                            provenance=Provenance.LIVE_API_USER_CONTEXT)
    posts.write_text(live.model_dump_json() + "\n")
    assert os.stat(posts).st_mode & 0o777 == 0o600
    ((sid, verdict),) = read_all(src)
    assert sid == "7302" and verdict.startswith(f"{O.CHAIN_BROKEN}: line 1 is not a line of")
    assert [n for n, _ in src.take_notices()] == [O.NEW_FILE, O.CHAIN_BROKEN]
    assert src.cursor() == "1"


def test_a_line_stamped_before_the_line_before_it_is_refused_alone(tmp_path):
    """The clock stepping backwards between two lines (a line not written by the writer, which
    refuses it): that line alone is refused; the chain holds, the next line is read."""
    posts = tmp_path / "posts.jsonl"
    O.start_new_file(posts)
    O.append_line(posts, ENTRY_TEXT)
    earlier = lines_of(posts)[0].post.published_at - timedelta(seconds=3)
    forge(posts, published_at=earlier, received_at=earlier)
    O.append_line(posts, CLOSE_TEXT)
    verdicts = [v for _, v in read_all(new_source(posts, tmp_path / "rt.sqlite3"))]
    assert verdicts[0] is None and verdicts[2] is None
    assert verdicts[1].startswith(f"{O.STAMP_BEFORE_PREVIOUS}: line 2 is stamped")


def test_the_lock_refuses_two_times_that_differ_and_a_revision(tmp_path):
    """What the line itself must say (the lock's per-line rule, ``P.operator_line_problem``): both
    times the same moment, revision 1, its author the owner."""
    assert P.operator_line_problem(an_operator_post()) is None
    later = AT + timedelta(seconds=1)
    assert P.operator_line_problem(an_operator_post(received_at=later)).startswith(
        f"{P.OPERATOR_TIMES_DIFFER}: published_at ")
    assert P.operator_line_problem(an_operator_post(revision=2, revised_at=later)).startswith(
        f"{P.OPERATOR_REVISION}: revision 2")
    assert P.operator_line_problem(an_operator_post(author_id="4242")).startswith(
        P.OPERATOR_LINE_NOT_OWNERS)


def test_a_chain_broken_while_the_session_runs_is_journaled_alerted_and_ends_at_a_new_file(
        tmp_path):
    """On the fake, the service running: the owner's opening acts; a line already read is then
    edited; the break is journaled and alerted once at the next poll (no new line needed); the
    line the writer appends after it (the file alone looks whole: its only line was edited in
    place) is refused, nothing of it acted on; after ``--new-file`` (the old file kept,
    untouched) the next line is read from the new file's first line and acts."""
    H = _paper()
    with H.PaperRun(tmp_path, instructions="operator") as run:
        run.cycle()
        run.advance(1)
        run.write(H.ENTRY_TEXT)
        run.cycle()
        run.cycles(2)
        (opening,) = run.decisions()
        assert opening["status"] == "EXECUTED", run.explain()
        run.posts.write_bytes(run.posts.read_bytes().replace(b"Target", b"Targxt"))  # edited
        run.cycles(1)
        (broken,) = [e["detail"] for e in run.service.store.events()
                     if e["event"] == O.CHAIN_BROKEN]
        assert (broken["line"], broken["lines_read"]) == (1, 1)
        assert broken["reason"] == "line 1, already read, was changed after it was read"
        alerts = [m for k, _, m in run.notifier.sent if k == O.CHAIN_BROKEN]
        assert len(alerts) == 1 and "--new-file" in alerts[0]
        # the file alone looks whole (its one line was edited in place), so the writer appends;
        # the service, which read that line before the edit, refuses what follows
        run.write(H.STOP_MOVE_TEXT)
        run.cycle()
        run.cycles(1)
        (refused,) = operator_refusals(run)
        assert refused["reason"].startswith(f"{O.CHAIN_BROKEN}: line 1, already read, was changed")
        assert len(run.decisions()) == 1 and len(run.frames()) == 3
        assert run.working()[0][2] == "BELOW 6650"
        edited = run.posts.read_bytes()
        kept = O.start_new_file(run.posts)
        run.write(H.STOP_MOVE_TEXT)
        run.cycle()
        run.cycles(1)
        assert kept.read_bytes() == edited
        assert [e["event"] for e in run.service.store.events()].count(O.NEW_FILE) == 1
        stop = run.decisions()[-1]
        assert (stop["action"], stop["status"]) == ("MODIFY", "EXECUTED"), run.explain()
        assert run.working()[0][2] == "BELOW 6700" and run.service.source.cursor() == "1"
        assert len(alerts) == 1 and len([k for k, _, _ in run.notifier.sent
                                         if k == O.CHAIN_BROKEN]) == 1


# ================================================================== 4. the 90 seconds, on the fake


def signal_of(run, source_id: str) -> dict:
    (row,) = [s for s in run.service.store.signals() if s["source_id"] == source_id]
    return row


def record_decisions(run) -> list:
    """What the binding is told at each decision: the line's publication (the opening's send
    deadline counts the signal's age from it)."""
    told, decide = [], run.broker.set_decision

    def deciding(published_at):
        told.append(published_at)
        return decide(published_at)

    run.broker.set_decision = deciding
    return told


def record_frames(run) -> list:
    """The opening's send deadline in flight at each frame (the binding's, before the frame)."""
    sending, check = [], run.session.pre_send_check

    def pre_send(p, kind):
        sending.append(run.broker._sending)
        return check(p, kind)

    run.session.pre_send_check = pre_send
    return sending


@pytest.mark.parametrize("read_after", [0.0, 30.0, 87.0])
def test_an_operator_opening_is_decided_at_the_clock_and_executed(tmp_path, read_after):
    """An operator line is decided as a live line is: at the clock's now when it is read (never
    as of its stamp, never as history), its age counted from the writer's stamp; inside the 90
    seconds it is EXECUTED. The binding is told the stamp, so the opening's send deadline has the
    stamp plus the signal-age limit as one of its terms."""
    H = _paper()
    with H.PaperRun(tmp_path, instructions="operator") as run:
        told, sending = record_decisions(run), record_frames(run)
        run.cycle()
        run.advance(1)
        written = run.write(H.ENTRY_TEXT)
        stamp = datetime.fromisoformat(written["published_at"])
        run.advance(read_after)
        read_at = run.clock()
        run.cycle()
        run.cycles(2)
        (d,) = run.decisions()
        assert (d["action"], d["status"]) == ("OPEN", "EXECUTED"), run.explain()
        row = signal_of(run, written["source_id"])
        assert row["provenance"] == "OPERATOR_AUTHORED"
        assert datetime.fromisoformat(row["published_at"]) == stamp
        assert datetime.fromisoformat(row["received_at"]) == stamp
        decided = datetime.fromisoformat(row["decision_now"])
        assert read_at <= decided <= read_at + timedelta(seconds=5)  # the clock, not the stamp
        assert told[0] == stamp
        assert len(run.frames()) == 3 and run.protection() == ["CONFIRMED"]
        assert len(sending) == 3 and len({s for s in sending}) == 1
        deadline, why = sending[0]
        assert deadline <= stamp + timedelta(seconds=90)
        if read_after == 87.0:  # the stamp's term binds near the end of the 90 seconds
            assert (deadline, why) == (stamp + timedelta(seconds=90),
                                       "the post's publication + its signal-age limit")


@pytest.mark.parametrize("case", ["91 s after it was written", "stamped 10 s in the future",
                                  "written while the service was stopped"])
def test_an_operator_line_outside_the_90_seconds_is_refused_with_zero_frames(tmp_path, case):
    """The existing rule, unchanged (the gateway's signal-age rule, -5 s to +90 s): a line read
    91 s after it was written, one stamped in the future, and one written while the service was
    stopped and read 120 s later are each BLOCKED (SOURCE_STALE_OR_FUTURE) when read, decided at
    the clock (not as history): zero frames at the fake broker, nothing counted or working."""
    H = _paper()
    with H.PaperRun(tmp_path, instructions="operator") as run:
        run.cycle()
        run.advance(1)
        if case == "91 s after it was written":
            written = run.write(H.ENTRY_TEXT)
            run.advance(91)
        elif case == "stamped 10 s in the future":
            run.advance(10)
            written = run.write(H.ENTRY_TEXT)
            run.advance(-10)
        else:
            run.service.close()
            run.service = None
            written = run.write(H.ENTRY_TEXT)
            run.advance(120)
            run.start_service()
        read_at = run.clock()
        run.cycle()
        run.cycles(2)
        (d,) = run.decisions()
        assert (d["action"], d["status"], d["reasons"]) == (
            "OPEN", "BLOCK", ["SOURCE_STALE_OR_FUTURE"]), run.explain()
        decided = datetime.fromisoformat(signal_of(run, written["source_id"])["decision_now"])
        assert read_at <= decided <= read_at + timedelta(seconds=5)
        assert run.frames() == [] and run.tws.count("PLACE_ORDER") == 0
        assert run.submissions() == 0 and run.broker_position() == 0 and run.working() == []


def test_an_operator_close_read_after_the_90_seconds_keeps_both_exits(tmp_path):
    H = _paper()
    with H.PaperRun(tmp_path, instructions="operator") as run:
        run.cycle()
        run.advance(1)
        run.write(H.ENTRY_TEXT)
        run.cycle()
        run.cycles(2)
        assert run.decisions()[0]["status"] == "EXECUTED", run.explain()
        run.write(H.CLOSE_TEXT)
        run.advance(91)
        run.cycle()
        run.cycles(1)
        late = run.decisions()[-1]
        assert (late["action"], late["status"], late["reasons"]) == (
            "CLOSE", "BLOCK", ["SOURCE_STALE_OR_FUTURE"]), run.explain()
        assert len(run.frames()) == 3 and run.tws.count("CANCEL_ORDER") == 0
        assert run.protection() == ["CONFIRMED"] and run.ledger() == [1]


def test_an_operator_line_written_before_the_first_start_is_never_acted_on(tmp_path):
    """The first-start rule applies to an operator line as to a live one: a line stamped before
    the service's first start is consumed and journaled (POST_BEFORE_FIRST_START), never
    decided."""
    H = _paper()
    with H.PaperRun(tmp_path, instructions="operator") as run:
        first = run.service.first_start_at
        run.advance(-30)
        written = run.write(H.ENTRY_TEXT)
        run.advance(32)
        run.cycle()
        run.cycles(1)
        (event,) = [e["detail"] for e in run.service.store.events()
                    if e["event"] == "POST_BEFORE_FIRST_START"]
        assert event["source_id"] == written["source_id"]
        assert datetime.fromisoformat(event["published_at"]) < first
        assert run.decisions() == [] and run.frames() == []
        assert run.service.source.cursor() == "1"


@pytest.mark.parametrize("while_stopped", ["nothing", "line 2 edited"])
def test_a_restart_in_the_middle_of_an_operator_file_carries_on_with_the_chain(
        tmp_path, while_stopped):
    """On the fake: the opening and a stop change act; the service stops and starts again on the
    same state directory and file. Nothing changed meanwhile: the close written after the restart
    chains on and acts (flat). A line already read and edited while the service was stopped (the
    file alone still looks whole, so the writer appends): the close is refused, both exits stay."""
    H = _paper()
    from test_r2p_end_to_end import assert_flat_and_reconciled
    with H.PaperRun(tmp_path, instructions="operator") as run:
        run.cycle()
        run.advance(1)
        run.write(H.ENTRY_TEXT)
        run.cycle()
        run.cycles(2)
        run.write(H.STOP_MOVE_TEXT)
        run.cycle()
        run.cycles(1)
        assert run.decisions()[-1]["status"] == "EXECUTED", run.explain()
        run.service.close()
        run.service = None
        if while_stopped == "line 2 edited":
            run.posts.write_bytes(run.posts.read_bytes().replace(b"Moving", b"Mxving"))
        run.start_service()
        run.cycle()
        run.write(H.CLOSE_TEXT)
        run.cycle()
        run.cycles(2)
        if while_stopped == "nothing":
            close = run.decisions()[-1]
            assert (close["action"], close["status"]) == ("CLOSE", "EXECUTED"), run.explain()
            assert operator_refusals(run) == []
            assert_flat_and_reconciled(run)
            return
        (refused,) = operator_refusals(run)
        assert refused["reason"].startswith(f"{O.CHAIN_BROKEN}: line 2, already read, was changed")
        assert run.decisions()[-1]["action"] == "MODIFY" and run.tws.count("CANCEL_ORDER") == 0
        assert run.working()[0][2] == "BELOW 6700" and run.ledger() == [1]


# ================================================================== 5. kept apart


def _store_with_rows(state: Path) -> RuntimeStore:
    """A runtime store holding one decided row of each kind for the same family (invented)."""
    from tradingbot.tkl_interpreter import PointInTimeContext
    store = RuntimeStore(state / "runtime.sqlite3")
    for sid, provenance in (("7301", "LIVE_API_USER_CONTEXT"), ("op-x-1", "OPERATOR_AUTHORED")):
        signal = {"source_name": "replay", "source_id": sid, "post_id": sid, "revision": 1,
                  "post_hash": "0" * 64, "provenance": provenance, "verified_author": 1,
                  "text_complete": 1, "text_len": 10, "media_count": 0, "links": "[]",
                  "published_at": AT.isoformat(), "revised_at": None,
                  "received_at": AT.isoformat(), "interpreted_at": AT.isoformat(),
                  "decided_at": AT.isoformat(), "decision_now": AT.isoformat(),
                  "duplicate": 0, "hydrated": 0}
        action = {"action_id": "a1", "action": "OPEN", "timing": "NOW", "asset": "SPX",
                  "side": "LONG", "mapping_status": "APPROVED", "mapping_basis": None,
                  "mapping_reason": None, "mapping_family": "SPX", "broker_symbol": "SPY",
                  "status": "BLOCK", "reasons": '["SOURCE_STALE_OR_FUTURE"]', "order_ref": None,
                  "gate_decided_at": AT.isoformat()}
        store.record_signal(signal=signal, actions=[action], exceptions=[],
                            context=PointInTimeContext(), at=AT)
    return store


def test_the_coverage_report_counts_no_operator_row(tmp_path):
    """The coverage report (the publisher's instrument universe: the families the publisher named
    and what became of them) skips every row decided from an operator line: the owner wrote it,
    the publisher named nothing. A live row is counted as before."""
    from test_r2p_locks import OWNER_MAPPING

    from tradingbot.runtime.coverage import coverage_report
    from tradingbot.runtime.lifecycle import load
    from tradingbot.runtime.mapping import MappingPolicy
    policy = MappingPolicy.from_toml(OWNER_MAPPING)
    row = {"action": "OPEN", "status": "BLOCK", "reasons": ["SOURCE_STALE_OR_FUTURE"],
           "mapping_family": "SPX"}
    live = [r for r in coverage_report(policy, [{**row, "provenance": "LIVE_API_USER_CONTEXT"}])
            if r["family"] == "SPX"]
    assert live[0]["signals"] == 1 and live[0]["held"] == 1
    operator = [r for r in coverage_report(policy, [{**row, "provenance": "OPERATOR_AUTHORED"}])
                if r["family"] == "SPX"]
    assert operator == [] or operator[0]["signals"] == 0
    assert coverage_report(policy, [row]) == coverage_report(  # no provenance: as before
        policy, [{**row, "provenance": "LIVE_API_USER_CONTEXT"}])
    # through the lifecycle view (the Execution page's data), on a store with both rows
    from test_r2p_locks import _raw

    from tradingbot.runtime.config import parse_config
    config = parse_config(_raw(tmp_path, "mock", OWNER_MAPPING), base=tmp_path)
    config.paths.state_dir.mkdir(parents=True)
    _store_with_rows(config.paths.state_dir)
    view = load(config)
    (spx,) = [r for r in view["coverage"] if r["family"] == "SPX"]
    assert spx["signals"] == 1  # the live row only
    assert [r["provenance"] for r in view["lifecycle"]] == ["LIVE_API_USER_CONTEXT",
                                                            "OPERATOR_AUTHORED"]
    assert "evidence" not in view  # a mock config: as before


def test_an_operator_session_refuses_the_vocabulary_review_log(tmp_path):
    """The owner's vocabulary review log reads held lines as the publisher's vocabulary: an
    operator session refuses it at the config, with its own code; a live paper session takes it
    as before."""
    from tradingbot.runtime.config import (
        PAPER_OPERATOR_REVIEW_LOG_REFUSED,
        ConfigError,
        parse_config,
    )
    raw = _paper_raw(tmp_path, instructions="operator")
    raw["interpreter"] = {"review_log_path": str(tmp_path / "review.jsonl")}
    with pytest.raises(ConfigError, match=f"^{PAPER_OPERATOR_REVIEW_LOG_REFUSED}: "):
        parse_config(raw, base=tmp_path)
    raw["paper"]["instructions"] = "live"
    assert parse_config(raw, base=tmp_path).interpreter.review_log_path is not None


def test_an_operator_session_says_what_its_evidence_is_and_keeps_no_review_log(tmp_path):
    """On the fake: an operator session's start record (its inputs, as the start message prints
    them, the journal's PAPER_SESSION_INPUTS and SERVICE_START) and the lifecycle view (the
    Execution page's data) say "operator-authored: execution evidence, not publisher evidence";
    a review log given in a config built in code (it skips the config check) is refused by the
    service itself, before any cycle (the order session it was handed is closed again), and no
    review log is created."""
    H = _paper()
    from tradingbot.runtime.config import PAPER_OPERATOR_REVIEW_LOG_REFUSED, ConfigError
    from tradingbot.runtime.lifecycle import load
    statement = "operator-authored: execution evidence, not publisher evidence"
    assert P.OPERATOR_EVIDENCE == statement
    with H.PaperRun(tmp_path, instructions="operator") as run:
        run.cycle()
        run.advance(1)
        run.write(H.ENTRY_TEXT)
        run.cycle()
        run.cycles(1)
        events = {e["event"]: e["detail"] for e in run.service.store.events()}
        assert events["PAPER_SESSION_INPUTS"]["evidence"] == statement
        assert run.service.paper_inputs["evidence"] == statement
        assert events["SERVICE_START"]["evidence"] == statement
        view = load(run.config)
        assert view["evidence"] == statement
        assert [r["provenance"] for r in view["lifecycle"]] == ["OPERATOR_AUTHORED"]
        assert run.service.review_log is None
        run.service.close()
        run.service = None
        sessions = len(run.sessions)
        interp = run.config.interpreter.model_copy(
            update={"review_log_path": tmp_path / "private" / "review.jsonl"})
        run.config = run.config.model_copy(update={"interpreter": interp})
        with pytest.raises(ConfigError, match=f"^{PAPER_OPERATOR_REVIEW_LOG_REFUSED}: "):
            run.start_service()
        assert not (tmp_path / "private").exists()
        assert len(run.sessions) == sessions + 1  # its order session built, then closed
        assert run.service is None and len(run.frames()) == 3  # nothing more sent


def test_the_execution_page_shows_the_statement_for_an_operator_session(tmp_path, monkeypatch):
    pytest.importorskip("streamlit")
    from streamlit.testing.v1 import AppTest
    cfg = config_file(tmp_path)
    (tmp_path / "state").mkdir()
    _store_with_rows(tmp_path / "state")
    monkeypatch.setenv("TRADINGBOT_RUNTIME_CONFIG", str(cfg))
    at = AppTest.from_file(str(REPO / "dashboard" / "pages" / "8_Execution.py"),
                           default_timeout=60)
    at.run()
    assert not at.exception
    assert P.OPERATOR_EVIDENCE in [str(w.value) for w in at.get("warning")]


# ================================================================== the cases decided, on the fake


def test_a_line_refused_by_the_lock_and_written_again_acts_as_a_new_line(tmp_path):
    """A line the lock refuses (here its two times differ: not the writer's stamp) is consumed
    and refused once; the chain holds, so the same instruction written again with the writer is
    a new line (its own number, stamp and id) and acts."""
    H = _paper()
    with H.PaperRun(tmp_path, instructions="operator") as run:
        run.cycle()
        run.advance(1)
        forge(run.posts, text=H.ENTRY_TEXT, published_at=run.clock() - timedelta(seconds=2),
              received_at=run.clock())
        run.cycle()
        run.cycles(1)
        (refused,) = operator_refusals(run)
        assert refused["reason"].startswith(f"{P.OPERATOR_TIMES_DIFFER}: ")
        assert run.decisions() == [] and run.frames() == []
        written = run.write(H.ENTRY_TEXT)
        assert written["seq"] == 2 and written["source_id"] != refused["source_id"]
        run.cycle()
        run.cycles(2)
        (d,) = run.decisions()
        assert (d["action"], d["status"]) == ("OPEN", "EXECUTED"), run.explain()
        assert len(operator_refusals(run)) == 1


def test_an_operator_file_that_begins_with_a_live_line_acts_on_nothing_until_a_new_file(
        tmp_path):
    """On the fake: the session's file begins with a live line (written by other means): it is
    refused (not an operator line, and not a line of the writer), the chain is broken from line
    1 (journaled and alerted), and the writer refuses that file; the owner starts a new file and
    his line acts."""
    H = _paper()
    with H.PaperRun(tmp_path, instructions="operator") as run:
        run.cycle()
        run.advance(1)
        run.post(H.ENTRY_TEXT)  # the harness's live line
        run.cycle()
        run.cycles(1)
        (refused,) = operator_refusals(run)
        assert refused["reason"].startswith(
            f"{P.LINE_NOT_OPERATOR}: provenance LIVE_API_USER_CONTEXT; {O.CHAIN_BROKEN}: line 1 "
            "is not a line of the writer")
        assert [e["detail"]["line"] for e in run.service.store.events()
                if e["event"] == O.CHAIN_BROKEN] == [1]
        with pytest.raises(O.WriteRefused, match=O.CHAIN_BROKEN):
            run.write(H.ENTRY_TEXT)
        assert run.decisions() == [] and run.frames() == []
        O.start_new_file(run.posts)
        run.write(H.ENTRY_TEXT)
        run.cycle()
        run.cycles(2)
        (d,) = run.decisions()
        assert (d["action"], d["status"]) == ("OPEN", "EXECUTED"), run.explain()


def test_a_line_being_written_while_the_session_reads_is_waited_for(tmp_path):
    """On the fake: the writer's one write still in flight when a cycle reads (the last line
    without its end): nothing is read, refused or noticed; once the line is whole it acts."""
    H = _paper()
    with H.PaperRun(tmp_path, instructions="operator") as run:
        run.cycle()
        run.advance(1)
        run.write(H.ENTRY_TEXT)
        whole = run.posts.read_bytes()
        run.posts.write_bytes(whole[: len(whole) // 2])
        run.cycle()
        run.cycles(1)
        assert run.decisions() == [] and operator_refusals(run) == []
        assert O.CHAIN_BROKEN not in [e["event"] for e in run.service.store.events()]
        assert run.service.source.cursor() == "0"
        run.posts.write_bytes(whole)
        run._posted = True
        run.cycle()
        run.cycles(2)
        (d,) = run.decisions()
        assert (d["action"], d["status"]) == ("OPEN", "EXECUTED"), run.explain()


def test_a_clean_new_file_while_the_session_runs_alerts_no_break(tmp_path):
    """Round 5, (c1), on the fake: the opening acts; the owner starts a new file (the old one read
    to its end, never broken); the cycles before his next line raise no break and no alert; his
    stop change is read from the new file and acts; the new-file record carries no break."""
    H = _paper()
    with H.PaperRun(tmp_path, instructions="operator") as run:
        run.cycle()
        run.advance(1)
        run.write(H.ENTRY_TEXT)
        run.cycle()
        run.cycles(2)
        assert run.decisions()[0]["status"] == "EXECUTED", run.explain()
        O.start_new_file(run.posts)
        run.cycles(2)
        events = [e["event"] for e in run.service.store.events()]
        assert O.CHAIN_BROKEN not in events and O.NEW_FILE not in events
        assert O.CHAIN_BROKEN not in [k for k, _, _ in run.notifier.sent]
        run.write(H.STOP_MOVE_TEXT)
        run.cycle()
        run.cycles(1)
        stop = run.decisions()[-1]
        assert (stop["action"], stop["status"]) == ("MODIFY", "EXECUTED"), run.explain()
        (new_file,) = [e["detail"] for e in run.service.store.events() if e["event"] == O.NEW_FILE]
        assert new_file["old_broken"] is None and new_file["old_lines_read"] == 1
        assert O.CHAIN_BROKEN not in [k for k, _, _ in run.notifier.sent]


# ================================================================== round 5 (d): three fail-closed items


def test_service_problem_refuses_an_unknown_kind(tmp_path):
    """A config built in code (``model_copy`` skips the config check) with a kind that is neither
    "live" nor "operator" is refused; it no longer runs as a live session."""
    from tradingbot.runtime.sources import ReplayFileSource
    O.start_new_file(tmp_path / "posts.jsonl")
    plain = ReplayFileSource(tmp_path / "posts.jsonl", RuntimeStore(tmp_path / "rt.sqlite3"),
                             private=True)
    for kind in ("both", "LIVE", ""):
        problem = P.service_problem(broker=None, source=plain, allow_what_if_mapping=False,
                                    allow_candidate_lexicon=False, instructions=kind)
        assert problem.startswith("paper mode knows no instruction kind"), (kind, problem)


def test_a_deeply_nested_line_is_a_named_break_not_a_fault(tmp_path):
    """A complete line the JSON decoder cannot read without exhausting its recursion (a hostile
    line) is a defect: the chain breaks there, named and noticed; the reader does not fail at
    every poll, and the writer refuses the file with the same named break."""
    posts = tmp_path / "posts.jsonl"
    O.start_new_file(posts)
    O.append_line(posts, ENTRY_TEXT)
    with posts.open("a", encoding="ascii") as fh:
        fh.write("[" * 200000 + "]" * 200000 + "\n")
    with pytest.raises(RecursionError):
        json.loads(posts.read_text().splitlines()[1])
    src = new_source(posts, tmp_path / "rt.sqlite3")
    for _ in range(2):  # every poll reads it the same way: no SourceError
        read_all(src)
    ((event, detail),) = src.take_notices()
    assert (event, detail["line"], detail["reason"]) == (O.CHAIN_BROKEN, 2, "line 2 is not JSON")
    with pytest.raises(O.WriteRefused, match=f"^{O.CHAIN_BROKEN}: line 2 is not JSON"):
        O.append_line(posts, CLOSE_TEXT)


def test_a_new_file_is_refused_while_the_service_has_not_read_every_line(tmp_path):
    """``--new-file`` refuses (nothing changed) while the session's runtime store shows lines of
    the current file not yet read, unless ``--force``; once every line is read (or the store
    shows the file broken) it goes ahead. With no store (before the session) it goes ahead."""
    cfg = config_file(tmp_path)
    posts = tmp_path / "posts.jsonl"
    assert writer(cfg, ENTRY_TEXT).returncode == 0
    assert writer(cfg, STOP_MOVE_TEXT).returncode == 0
    (tmp_path / "state").mkdir()
    src = new_source(posts, tmp_path / "state" / "runtime.sqlite3")
    (first, _) = src.poll()
    src.commit(first)  # the service read line 1 only
    before = posts.read_bytes()
    out = writer(cfg, "--new-file")
    assert out.returncode == 2 and "1 line(s) of the current file are not yet read" in out.stderr
    assert posts.read_bytes() == before and not list(tmp_path.glob("posts.jsonl.*.kept"))
    assert writer(cfg, CLOSE_TEXT, "--force").returncode == 2  # --force goes with --new-file only
    assert posts.read_bytes() == before
    read_all(src)  # line 2 read
    assert O.unread_lines(posts, tmp_path / "state" / "runtime.sqlite3") == 0
    out = writer(cfg, "--new-file")
    assert out.returncode == 0, out.stderr
    assert writer(cfg, ENTRY_TEXT).returncode == 0  # the new file's line 1, not yet read
    out = writer(cfg, "--new-file", "--force")
    assert out.returncode == 0, out.stderr
    assert len(list(tmp_path.glob("posts.jsonl.*.kept"))) == 2
