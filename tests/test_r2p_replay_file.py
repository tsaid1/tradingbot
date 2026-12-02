"""THE REPLAY FILE and the session's inputs (correction round 1, the independent review's section 1,
item 7 of 10 (c)), offline, on the FAKE SDK session (``tests/r2p_harness.py``). Requires the real
``ibapi``. No socket, no private file, invented data only.

In paper mode the replay file is the instruction source: any process that could append a line
asserting a verified author would cause a share to be traded. It is held to the order config's own
rule: the user's own regular file, no symlink, not readable by others (0600); refused at start
before any session, and not read at any poll while it is not. At start the runtime records the
SHA-256 of the runtime config (as read and parsed), the lexicon (as parsed) and the replay file, for
the session's approval to name.
"""
from __future__ import annotations

import hashlib
import json
import os

import pytest

pytest.importorskip("ibapi")

from r2p_harness import ENTRY_TEXT, PaperRun
from test_r2p_locks import OWNER_MAPPING, _raw

from tradingbot.runtime import paper as P
from tradingbot.runtime.config import ConfigError, load_config, parse_config


def started(run: PaperRun) -> list[dict]:
    return [e["detail"] for e in run.service.store.events()
            if e["event"] == "PAPER_SESSION_INPUTS"]


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604, 0o660])
def test_a_replay_file_others_can_read_is_refused_before_any_session(tmp_path, mode):
    with PaperRun(tmp_path) as run:
        sessions = len(run.sessions)
        os.chmod(run.posts, mode)
        with pytest.raises(ConfigError, match="replay file .* must not be group/world accessible"):
            run.restart()
        assert len(run.sessions) == sessions  # refused before any order session was built


def test_a_replay_file_of_another_user_is_refused(tmp_path, monkeypatch):
    with PaperRun(tmp_path) as run:
        real = os.getuid()
        monkeypatch.setattr(os, "getuid", lambda: real + 1)
        with pytest.raises(ConfigError, match="must be owned by the user running the service"):
            run.restart()


def test_a_replay_file_that_is_a_symlink_is_refused(tmp_path):
    with PaperRun(tmp_path) as run:
        target = tmp_path / "elsewhere.jsonl"
        target.write_text("")
        os.chmod(target, 0o600)
        run.posts.unlink()
        run.posts.symlink_to(target)
        with pytest.raises(ConfigError, match="not a symlink"):
            run.restart()


def test_a_replay_file_opened_to_others_mid_session_is_not_read(tmp_path):
    with PaperRun(tmp_path) as run:
        run.cycle()
        os.chmod(run.posts, 0o644)
        run.advance(1)
        run.post(ENTRY_TEXT)
        report = run.cycle()
        assert any("replay file refused" in f for f in report.faults), report.faults
        assert run.decisions() == [] and run.frames() == []
        assert run.service.health["source"].consecutive_failures == 1
        os.chmod(run.posts, 0o600)
        for _ in range(4):  # past the source's backoff
            run.advance(2)
            run.cycle()
        assert len(run.decisions()) == 1


def test_the_session_inputs_are_recorded_at_start(tmp_path):
    lexicon = tmp_path / "lexicon.json"
    lexicon.write_text("{}\n")
    with PaperRun(tmp_path) as run:
        run.post(ENTRY_TEXT)
        (inputs,) = started(run)
        assert inputs == {"experiment": P.EXPERIMENT_NAME, "runtime_config_sha256": None,
                          "lexicon_sha256": None,
                          "replay_file_sha256": hashlib.sha256(b"").hexdigest(),
                          "mapping_sha256": P.MAPPING_SHA256}
        assert run.service.paper_inputs == inputs == run.service.store.get("paper_inputs")
        # restarted with a lexicon, the replay file as it is now (one post appended)
        run.config = parse_config({**run.raw, "interpreter": {"lexicon_path": str(lexicon)}},
                                  base=run.root)
        run.restart()
        latest = started(run)[-1]
        assert latest["lexicon_sha256"] == hashlib.sha256(lexicon.read_bytes()).hexdigest()
        assert latest["replay_file_sha256"] == hashlib.sha256(run.posts.read_bytes()).hexdigest()


def test_load_config_records_the_digest_of_the_bytes_it_parsed(tmp_path):
    raw = _raw(tmp_path, mapping=OWNER_MAPPING)
    lines = []
    for table, values in raw.items():
        if not isinstance(values, dict):
            lines.insert(0, f"{table} = {json.dumps(values)}")
            continue
        lines.append(f"[{table}]")
        lines += [f"{k} = {json.dumps(v)}" for k, v in values.items()]
    path = tmp_path / "runtime.toml"
    path.write_text("\n".join(lines) + "\n")
    config = load_config(path)
    assert config.source_sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    assert config.model_copy(update={"mode": "mock"}).source_sha256 == config.source_sha256
    assert parse_config(raw, base=tmp_path).source_sha256 is None  # parsed in memory
    with pytest.raises(ValueError):  # never a key of the file
        parse_config({**raw, "_source_sha256": "x"}, base=tmp_path)


@pytest.mark.parametrize("provenance", ["LIVE_API_USER_CONTEXT", "MANUAL"])
def test_why_every_line_is_written_live_with_the_moment_it_is_written(tmp_path, provenance):
    """The runbook's rule for the replay file (correction round 2, the review of 9b41e1f, before
    any session item 4 (b)): the owner writes each line at the moment of the instruction, with
    that moment as ``published_at`` and the provenance ``LIVE_API_USER_CONTEXT``, the one the
    runtime decides at the moment it reads it, so the signal-age rule counts from
    ``published_at``. With any other provenance a line would be replayed as history (decided as
    of its own publication, every quote read stamped no later than that, outside the signal-age
    rule): since the provenance lock (correction round 3, DECIDED 82) paper mode refuses it
    before anything acts on it (``PAPER_REPLAY_LINE_NOT_LIVE``, journaled and alerted; nothing
    decided). Before the lock, this close was refused only incidentally (its quote judged
    stale), with a record that said nothing about the instruction's age
    (``tests/test_r2p_provenance.py`` has the lock's own tests)."""
    from datetime import timedelta

    from r2p_harness import CLOSE_TEXT
    from test_r2p_end_to_end import opened

    from tradingbot.source_events import Provenance, SourcePost
    with PaperRun(tmp_path) as run:
        opened(run)
        run.advance(110)  # well past the first start (a live line before it is never read)
        run.cycle()
        now = run.clock()
        line = SourcePost(source_id="7399", post_id="7399", revision=1, author_id="1",
                          verified_author=True, text=CLOSE_TEXT, text_complete=True,
                          published_at=now - timedelta(seconds=120), received_at=now,
                          provenance=Provenance(provenance))
        with run.posts.open("a", encoding="utf-8") as fh:
            fh.write(line.model_dump_json() + "\n")
        run.cycle()
        run.cycles(2)
        close = run.decisions()[-1]
        if provenance == "LIVE_API_USER_CONTEXT":  # the rule holds: retained, not acted on
            assert close["action"] == "CLOSE", close
            assert close["status"] == "BLOCK" and "SOURCE_STALE_OR_FUTURE" in close["reasons"]
            assert len(run.frames()) == 3 and run.ledger() == [1]
        else:  # not written live: refused by the provenance lock, nothing of it decided
            assert close["action"] == "OPEN", run.explain()  # the opening's, still the last
            (refused,) = [e["detail"] for e in run.service.store.events()
                          if e["event"] == "PAPER_REPLAY_LINE_NOT_LIVE"]
            assert (refused["source_id"], refused["provenance"]) == ("7399", provenance)
            assert len(run.frames()) == 3 and run.ledger() == [1]
