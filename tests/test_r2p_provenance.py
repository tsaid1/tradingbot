"""THE PROVENANCE LOCK of paper mode (the owner's decision of 2 December 2026, DECIDED 82; the
review of e797369, section 5). Invented data only; no socket, no private file.

In paper mode every line of the replay file is the owner's instruction, written live. A line whose
provenance is not ``LIVE_API_USER_CONTEXT`` would be decided as history (as of its own publication,
every quote read stamped no later than that), so the signal-age rule would never refuse it: an
opening caught only by its send deadline, a stop move that can pass, and, once a close works with
the session's production timings, a late close that would execute. Paper mode refuses such a line
before anything acts on it, with its own reason (``PAPER_REPLAY_LINE_NOT_LIVE``), journaled and
alerted. The line is consumed: never interpreted, never observed into the publisher's book (so
the lines that follow are read against the book as the live lines made it), never mapped, gated,
decided or executed, and no quote is read for it. Mock and shadow modes are unchanged.

The SDK-free tests at the top need no broker SDK; the end-to-end ones run the runtime's own
assembly in mode "paper" on the FAKE SDK session (``tests/r2p_harness.py``) and need the real
``ibapi``.
"""
from __future__ import annotations

import json
from datetime import timedelta

import pytest

from tradingbot.runtime import paper as P
from tradingbot.runtime.sources import ReplayFileSource, SourceError
from tradingbot.runtime.store import RuntimeStore
from tradingbot.source_events import Provenance, SourcePost

NOT_LIVE = [p for p in Provenance if p is not Provenance.LIVE_API_USER_CONTEXT]


def a_line(text: str, provenance: Provenance, *, sid: str = "7390", at=None) -> SourcePost:
    from datetime import UTC, datetime
    at = at or datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
    return SourcePost(source_id=sid, post_id=sid, revision=1, author_id="4242",
                      verified_author=True, text=text, text_complete=True, published_at=at,
                      received_at=at, provenance=provenance)


# ================================================================== the rule, SDK-free


@pytest.mark.parametrize("provenance", list(Provenance))
def test_only_the_live_provenance_passes_the_lock(provenance):
    problem = P.line_problem(a_line("Closing our $SPX long.", provenance))
    if provenance is Provenance.LIVE_API_USER_CONTEXT:
        assert problem is None
    else:
        assert problem == f"{P.LINE_NOT_LIVE}: provenance {provenance.value}"


def test_what_a_replay_file_line_needs_to_pass_the_lock(tmp_path):
    """What any writer of the replay file (the owner by hand, or a source that appends lines for
    him) must give a line, read exactly as paper mode reads it (``ReplayFileSource``, private, the
    source's own provenance left at its default, as ``runtime.app.build_source`` builds it): a
    ``SourcePost`` record whose ``provenance`` is ``LIVE_API_USER_CONTEXT`` passes; the same record
    with any other provenance is refused by the lock; a record without a provenance is not a valid
    post (the source stops at it: nothing is read past it); an archive record (G0 shape) takes the
    source's provenance, which is never the live one, and is refused."""
    import os
    path = tmp_path / "posts.jsonl"
    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    live = a_line("We are now long $SPX, 6800 now.", Provenance.LIVE_API_USER_CONTEXT)
    manual = a_line("Closing our $SPX long.", Provenance.MANUAL, sid="7391")
    path.write_text(live.model_dump_json() + "\n" + manual.model_dump_json() + "\n")
    os.chmod(path, 0o600)
    source = ReplayFileSource(path, store, private=True)
    assert source.provenance is not Provenance.LIVE_API_USER_CONTEXT  # never live by default
    read = source.poll()
    assert [p.provenance for p in read] == [Provenance.LIVE_API_USER_CONTEXT, Provenance.MANUAL]
    assert [P.line_problem(p) is None for p in read] == [True, False]
    # without a provenance: not a valid post; the source stops there
    record = json.loads(live.model_dump_json())
    del record["provenance"]
    path.write_text(json.dumps(record) + "\n")
    with pytest.raises(SourceError, match="not a valid post"):
        ReplayFileSource(path, RuntimeStore(tmp_path / "r2.sqlite3"), private=True).poll()
    # an archive record takes the source's provenance: refused
    path.write_text(json.dumps({"id": "7392", "created_at": "2026-12-16T15:00:00.000Z",
                                "author_id": "4242", "text": "Closing our $SPX long."}) + "\n")
    g0 = ReplayFileSource(path, RuntimeStore(tmp_path / "r3.sqlite3"), private=True,
                          expected_author_id="4242")
    (post,) = g0.poll()
    assert post.provenance is not Provenance.LIVE_API_USER_CONTEXT
    assert P.line_problem(post) is not None


def test_mock_mode_has_no_lock_a_synthetic_line_is_decided_as_before(tmp_path):
    """The lock is paper mode's only: in mock mode a line of any provenance is decided as before
    (here the mock harness's SYNTHETIC entry)."""
    from runtime_harness import ENTRY, Runtime, post
    rt = Runtime(tmp_path, [post("1", 0, ENTRY)])
    try:
        rt.run(3)
        events = [e["event"] for e in rt.store.events()]
        assert P.LINE_NOT_LIVE not in events
        assert [a["status"] for a in rt.store.signal_actions()] == ["EXECUTED"]
    finally:
        rt.service.close()


# ================================================================== on the fake, end to end


def _paper():
    pytest.importorskip("ibapi")
    import r2p_harness
    return r2p_harness


def write(run, text: str, provenance: Provenance, *, sid: str) -> None:
    """A line written now, published now, with this provenance (the harness's ``post`` writes
    the live one)."""
    now = run.clock()
    line = a_line(text, provenance, sid=sid, at=now)
    with run.posts.open("a", encoding="utf-8") as fh:
        fh.write(line.model_dump_json() + "\n")


def refusals(run) -> list[dict]:
    return [e["detail"] for e in run.service.store.events() if e["event"] == P.LINE_NOT_LIVE]


@pytest.mark.parametrize("provenance", NOT_LIVE, ids=[p.value for p in NOT_LIVE])
def test_an_opening_not_written_live_is_refused_before_anything_acts(tmp_path, provenance):
    H = _paper()
    with H.PaperRun(tmp_path) as run:
        run.cycle()
        run.advance(1)
        reads = len(run.broker.quote_reports)
        write(run, H.ENTRY_TEXT, provenance, sid="7381")
        run.cycle()
        run.cycles(2)
        # refused, journaled with its own reason, by identifiers only
        (event,) = refusals(run)
        assert event["reason"] == f"{P.LINE_NOT_LIVE}: provenance {provenance.value}"
        assert (event["source_id"], event["post_id"], event["revision"], event["provenance"]) == (
            "7381", "7381", 1, provenance.value)
        assert H.ENTRY_TEXT not in json.dumps(event)
        # alerted once, its text never in it
        alerts = [(k, m) for k, _, m in run.notifier.sent if k == P.LINE_NOT_LIVE]
        assert len(alerts) == 1 and "7381" in alerts[0][1] and provenance.value in alerts[0][1]
        assert H.ENTRY_TEXT not in alerts[0][1]
        # nothing of it acted: no decision, no frame, no quote read, consumed (not refused again)
        assert run.decisions() == [] and run.service.store.signal_actions() == []
        assert run.frames() == [] and run.submissions() == 0
        assert len(run.broker.quote_reports) == reads
        assert run.service.source.cursor() == "1"
        # the publisher's book: untouched (not even seen)
        ctx = run.service.interpreter.context
        assert ctx.ideas == {} and ("7381", 1) not in ctx.seen_posts


def test_each_instruction_replayed_as_history_is_refused_and_the_live_ones_act(tmp_path):
    """The lifecycle of a session, each instruction written first as history (MANUAL), then
    live: the history line of an opening, a stop change, a reduction and a close is each refused,
    nothing of it acted on; the live line that follows acts on the book as the live lines made it
    (the refused opening did not enter the book: the live one is an OPEN, never an ADD)."""
    H = _paper()
    from test_r2p_end_to_end import assert_flat_and_reconciled
    with H.PaperRun(tmp_path) as run:
        run.cycle()
        run.advance(1)
        write(run, H.ENTRY_TEXT, Provenance.MANUAL, sid="7381")
        run.cycle()
        assert run.decisions() == [] and run.frames() == []
        run.post(H.ENTRY_TEXT)  # live
        run.cycle()
        run.cycles(2)
        (opening,) = run.decisions()
        assert (opening["action"], opening["status"]) == ("OPEN", "EXECUTED"), run.explain()
        stop, target = (f["order_id"] for f in run.frames()[1:])
        for text, sid in ((H.STOP_MOVE_TEXT, "7382"), ("Selling half of our $SPX long.", "7383"),
                          (H.CLOSE_TEXT, "7384")):
            write(run, text, Provenance.MANUAL, sid=sid)
            run.cycle()
            run.cycles(1)
            assert len(run.decisions()) == 1, run.explain()  # nothing decided
            assert len(run.frames()) == 3 and run.tws.count("CANCEL_ORDER") == 0
            assert run.working()[0][2] == "BELOW 6650" and run.protection() == ["CONFIRMED"]
            assert run.ledger() == [1] and run.broker_position() == 1
        assert [e["source_id"] for e in refusals(run)] == ["7381", "7382", "7383", "7384"]
        run.post(H.STOP_MOVE_TEXT)  # live: acts
        run.cycle()
        run.cycles(1)
        assert run.decisions()[-1]["status"] == "EXECUTED"
        assert run.working()[0][2] == "BELOW 6700"
        run.post(H.CLOSE_TEXT)  # live: acts
        run.cycle()
        run.cycles(2)
        close = run.decisions()[-1]
        assert (close["action"], close["status"]) == ("CLOSE", "EXECUTED"), run.explain()
        for oid in (stop, target):
            assert run.tws.orders[oid].status == "Cancelled"
        assert_flat_and_reconciled(run)


def test_a_late_close_written_as_history_is_refused_by_the_lock_not_by_chance(tmp_path):
    """The reason for the lock (the review's section 5, item 3): a close written 120 s before it
    is read, with any provenance but the live one, is refused by the lock itself, before any
    quote is judged; written live, the same line is retained by the signal-age rule. Either way
    the share keeps both exits."""
    H = _paper()
    from test_r2p_end_to_end import opened
    with H.PaperRun(tmp_path) as run:
        opened(run)
        run.advance(110)
        run.cycle()
        now = run.clock()
        for sid, provenance in (("7391", Provenance.MANUAL),
                                ("7392", Provenance.LIVE_API_USER_CONTEXT)):
            line = a_line(H.CLOSE_TEXT, provenance, sid=sid, at=now - timedelta(seconds=120))
            line = line.model_copy(update={"received_at": now})
            with run.posts.open("a", encoding="utf-8") as fh:
                fh.write(line.model_dump_json() + "\n")
        run.cycle()
        run.cycles(1)
        assert [e["source_id"] for e in refusals(run)] == ["7391"]
        late = run.decisions()[-1]
        assert late["action"] == "CLOSE" and late["status"] == "BLOCK"
        assert late["reasons"] == ["SOURCE_STALE_OR_FUTURE"]
        assert len(run.decisions()) == 2  # the opening and the live late close only
        assert len(run.frames()) == 3 and run.tws.count("CANCEL_ORDER") == 0
        assert run.protection() == ["CONFIRMED"] and run.ledger() == [1]


# ================================================================== F1: no compression in paper mode
# The lead's addition to correction round 3 (finding F1, the owner's to accept): the same hole as a
# line not written live, by another route. A compressed replay source rebases every line onto the
# service clock from the first one read, so a line written while the service was not reading
# would look just written and pass the signal-age rule; after the close fix a late close would
# execute through it. A paper config with `compression` is refused at parse, before anything is
# built (PAPER_SOURCE_COMPRESSION_REFUSED); every other mode keeps it as before.


@pytest.mark.parametrize("compression", [1.0, 60.0, 0.5, 1])
def test_a_paper_config_with_compression_is_refused_with_its_own_code(tmp_path, compression):
    from test_r2p_locks import PAPER_MAPPING, _raw

    from tradingbot.runtime.config import PAPER_COMPRESSION_REFUSED, ConfigError, parse_config
    raw = _raw(tmp_path, "paper", PAPER_MAPPING)
    raw["source"]["compression"] = compression
    with pytest.raises(ConfigError, match=f"^{PAPER_COMPRESSION_REFUSED}: "):
        parse_config(raw, base=tmp_path)
    del raw["source"]["compression"]  # without the key: accepted, read without compression
    assert parse_config(raw, base=tmp_path).source.compression is None


def test_the_service_script_refuses_it_before_anything_is_built(tmp_path):
    """As the owner starts a session (``scripts/run_service.py --config``): refused at once, with
    its code; no service, no session, no state directory."""
    from test_r2p_liveness import paper_config, run

    from tradingbot.runtime.config import PAPER_COMPRESSION_REFUSED
    cfg = paper_config(tmp_path)
    text = cfg.read_text()
    assert text.count('[source]\nkind = "replay"\n') == 1
    cfg.write_text(text.replace('[source]\nkind = "replay"\n',
                                '[source]\nkind = "replay"\ncompression = 1.0\n'))
    out = run("scripts/run_service.py", "--config", str(cfg))
    assert out.returncode == 2 and PAPER_COMPRESSION_REFUSED in out.stderr, out.stderr
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize("mode", ["mock", "shadow"])
def test_every_other_mode_keeps_compression_as_before(tmp_path, mode):
    """Mock mode takes `compression` or not; shadow mode still needs it for a replay source."""
    from test_r2p_locks import _raw

    from tradingbot.runtime.config import ConfigError, parse_config
    raw = _raw(tmp_path, mode)
    if mode == "shadow":
        raw.update(shadow={"paper_config": "p.toml"})
        raw["execution"] = {**raw["execution"], "expected_account": "SIM-SHADOW-0001"}
        with pytest.raises(ConfigError, match="a replay source needs compression"):
            parse_config(raw, base=tmp_path)
    else:
        assert parse_config(raw, base=tmp_path).source.compression is None
    for value in (1.0, 60.0):
        raw["source"]["compression"] = value
        assert parse_config(raw, base=tmp_path).source.compression == value


@pytest.mark.parametrize("config", ["compression in the paper config",
                                    "the runbook's paper config, no compression"])
def test_the_200_second_old_opening_is_refused_before_any_order_is_sent(tmp_path, config):
    """THE OWNER'S PROOF (DECIDED 89: "Show that the 200-second-old opening is refused before any
    order is sent"), on the fake. An opening line written live 200 s before the service reads it
    (the case F1 measured: with `compression = 1.0` it was EXECUTED, three frames sent):

    * with `compression` in the paper config: refused at the config, with the lock's own code,
      before anything is built: no order session built for it, the line never read, zero frames;
    * with the runbook's paper config (no `compression`): read and BLOCKED by the gateway's
      signal-age rule (SOURCE_STALE_OR_FUTURE): zero frames, nothing counted, nothing working at
      the fake broker, no execution, no position."""
    H = _paper()
    from tradingbot.runtime.config import PAPER_COMPRESSION_REFUSED, ConfigError, parse_config
    with H.PaperRun(tmp_path) as run:
        run.cycle()
        run.advance(300)  # past the service's first start, so that the line's age decides
        run.cycle()
        written = run.clock() - timedelta(seconds=200)  # written 200 s before it is read
        line = a_line(H.ENTRY_TEXT, Provenance.LIVE_API_USER_CONTEXT, sid="7399", at=written)
        with run.posts.open("a", encoding="utf-8") as fh:
            fh.write(line.model_dump_json() + "\n")
        if config == "compression in the paper config":
            run.service.close()  # the process stops; the owner starts it with this config
            run.service = None
            sessions = len(run.sessions)
            raw = {**run.raw, "source": {**run.raw["source"], "compression": 1.0}}
            with pytest.raises(ConfigError, match=f"^{PAPER_COMPRESSION_REFUSED}: "):
                run.config = parse_config(raw, base=run.root)
                run.start_service()  # never reached
            assert run.service is None and len(run.sessions) == sessions  # no session built
        else:
            assert run.service.source.compression is None and not run.service.source.realtime
            run.cycle()
            run.cycles(2)
            (d,) = run.decisions()
            assert (d["action"], d["status"], d["reasons"]) == (
                "OPEN", "BLOCK", ["SOURCE_STALE_OR_FUTURE"]), run.explain()
            assert run.submissions() == 0 and run.broker_position() == 0
        # either way: before any order is sent
        assert run.frames() == [] and run.tws.count("PLACE_ORDER") == 0
        assert not [o for o in run.tws.orders.values() if o.working] and run.tws.execs == []
