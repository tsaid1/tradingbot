"""THE COLLECTOR'S HANDOFF as paper mode's source (DECIDED 76, 78), SDK-free: every rule of
``runtime.sources.DeliveryFileSource`` and of its config, on INVENTED delivery lines written exactly
as the S&P 500 collector writes them (``tests/dlv_handoff.py``; the shape pinned against the
collector's own code when its folder is here). No socket, no private folder, invented data only.
The same rules through the paper runtime on the fake SDK session: ``tests/test_dlv_paper.py``."""
from __future__ import annotations

import ast
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from dlv_handoff import AUTHOR, Handoff, event_line, inside, opened_paths, post_line, snowflake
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
    DELIVERY_EVENT_KINDS,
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
             post_line(snowflake(T, 4), T, T + timedelta(seconds=50), text=EDIT, revision=2,
                       source_id=snowflake(T, 1), revised=T + timedelta(seconds=48))]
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


@pytest.mark.parametrize(("what", "raw"), [
    ("not JSON", b'{"kind": "POST",\n'),
    ("a JSON list", b"[1, 2]\n"),
    ("an unknown kind", b'{"kind":"READING","seq":1}\n'),
    # a line with every field of a post but another kind (a line of the review's own record,
    # for example) or none: never taken as a post
    ("a post's fields under another kind", "set:kind=READING"),
    ("a post's fields with no kind", "drop:kind"),
    ("a POST without its receipt time", "drop:received_at"),
    ("a POST without its text", "drop:text"),
    ("a POST with a naive time", "set:published_at=2026-12-09T15:00:01"),
    ("a first revision with an edit time", "set:revised_at=2026-12-09T15:00:09Z"),
])
def test_a_malformed_line_stops_the_source_and_nothing_is_consumed(tmp_path, handoff, what, raw):
    from dlv_handoff import canonical

    good = entry()
    handoff.append(good)
    if isinstance(raw, str):
        bad = entry(2, published=T + timedelta(seconds=9))
        op, arg = raw.split(":", 1)
        if op == "drop":
            del bad[arg]
        else:
            key, value = arg.split("=", 1)
            bad[key] = value
        raw = canonical(bad) + b"\n"
    handoff.append_raw(raw)
    src, _ = source(tmp_path, handoff)
    with pytest.raises(SourceError, match="is not a valid delivery line"):
        src.poll()
    assert src.cursor() == "0"  # nothing consumed, the good post before it included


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
