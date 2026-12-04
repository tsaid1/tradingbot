"""THE DELIVERY FILE'S PREFLIGHT (``scripts/dlv_preflight.py``; the review of d68dd24, section 8),
SDK-free, on INVENTED delivery files only: it reads a delivery file through the source's own
owner-only rule and parser (``runtime.sources.scan_delivery``) and prints codes and numbers only,
never a post's text, id, author or time; it writes nothing and changes no state. Running it on the
real delivery file is the owner's decision, never a test's."""
from __future__ import annotations

import hashlib
import json
import os
import re
import runpy
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from dlv_handoff import (
    AUTHOR,
    Handoff,
    canonical,
    event_line,
    iso,
    opened_paths,
    post_line,
    snowflake,
)

from tradingbot.runtime.sources import (
    DELIVERY_SOURCE_STOPPED,
    DeliveryFileSource,
    SourceError,
)
from tradingbot.runtime.store import RuntimeStore

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "dlv_preflight.py"
TOOL = runpy.run_path(str(SCRIPT), run_name="not_main")
T = datetime(2026, 12, 9, 15, 0, 1, tzinfo=UTC)
TEXTS = ["INVENTED: an opening post.", "INVENTED: a close.", "INVENTED: the opening, edited.",
         "INVENTED: a remark."]


def run(path: Path, *args: str, capsys) -> tuple[int, str]:
    code = TOOL["main"]([str(path), *args])
    return code, capsys.readouterr().out


def report(path: Path, *args: str, capsys) -> tuple[int, dict]:
    code, out = run(path, "--json", *args, capsys=capsys)
    return code, json.loads(out)


def good_file(root: Path) -> tuple[Handoff, list[dict], list[float]]:
    """A run with posts whose ids carry their publication within the tolerance (and an edit), the
    collector's other lines, a blank line and a write in progress. Returns the lines and the
    offsets (id's time less the line's) the preflight must find."""
    h = Handoff(root)
    lines, offsets = [], []
    h.append(event_line("START_POINT", at="2026-12-09T14:59:00Z", mode="WINDOW_START",
                        since_id_set=False),
             event_line("START", at="2026-12-09T14:59:30Z", test=False))
    for n, (lag, text) in enumerate([(0.0, TEXTS[0]), (0.731, TEXTS[1]), (-0.25, TEXTS[3])], 1):
        published = T + timedelta(seconds=20 * n)
        line = post_line(snowflake(published + timedelta(seconds=lag), n), published,
                         published + timedelta(seconds=3), text=text,
                         window="OUT" if n == 3 else "IN")
        lines.append(line)
        offsets.append(lag)
    edited = T + timedelta(seconds=90, milliseconds=400)
    edit = post_line(snowflake(edited, 9), T + timedelta(seconds=20), edited + timedelta(seconds=2),
                     text=TEXTS[2], revision=2, source_id=lines[0]["post_id"],
                     revised=edited.replace(microsecond=0))
    offsets += [0.0, 0.4]  # the root's id against the publication, the edit's against its time
    h.append(lines[0], event_line("GAP", code="RATE_LIMITED", at="2026-12-09T15:00:30Z",
                                  retry_after=60, **{"from": "2026-12-09T15:00:10Z"}),
             event_line("GAP_END", code="RATE_LIMITED", to="2026-12-09T15:00:40Z",
                        **{"from": "2026-12-09T15:00:30Z"}),
             lines[1], lines[0], lines[2], edit)
    h.append_raw(b"\n")
    h.append(event_line("STOP", at="2026-12-09T15:02:00Z", code="MAX_POLLS"))
    h.append_raw(canonical(post_line(snowflake(T, 50), T, T, text=TEXTS[3]))[:30])  # in progress
    return h, [*lines, edit], offsets


def never_a_value(out: str, h: Handoff, lines: list[dict]) -> None:
    """Codes and numbers only: never a post's text, id, author or time, nor the file's path."""
    for line in lines:
        for key in ("text", "post_id", "source_id", "published_at", "received_at", "revised_at"):
            if line.get(key):
                assert line[key] not in out, key
    for value in (*TEXTS, AUTHOR, str(h.path), str(h.folder), "delivery.jsonl"):
        assert value not in out


def test_a_good_file_passes_and_its_offsets_are_measured(tmp_path, capsys):
    h, lines, offsets = good_file(tmp_path / "collector")
    code, r = report(h.path, capsys=capsys)
    assert code == 0 and r["result"] == "PASS" and r["every_line_passes"] is True
    assert r["first_failing_line"] is None and r["failing_lines_by_code"] == {}
    data = h.path.read_bytes()
    assert r["file"] == {"bytes": len(data), "cap_bytes": 16 * 1024 * 1024,
                         "percent_of_cap": round(100 * len(data) / (16 * 1024 * 1024), 3),
                         "sha256": hashlib.sha256(data).hexdigest(), "lines": 11,
                         "longest_line_bytes": max(len(x) for x in data.split(b"\n")),
                         "line_cap_bytes": 256 * 1024, "unterminated_tail_bytes": 30}
    assert r["lines_by_kind"] == {"POST": 5, "ALIVE": 0, "GAP": 1, "GAP_END": 1, "START": 1,
                                  "START_POINT": 1, "STOP": 1, "BLANK": 1,
                                  "NOT_A_DELIVERY_LINE": 0}
    assert r["posts"] == {"read": 4, "same_version_again": 1, "edits": 1, "read_past": 0}
    assert r["ended_test_mode_runs"] == {"runs": 0, "posts_read_past": 0,
                                         "code": "TEST_MODE_RUN_ENDED"}
    assert r["collector_test_mode_runs"] == 0
    assert r["tool_version"] == {"sp500-follow/1": 10} and r["window"] == {"IN": 4, "OUT": 1}
    o = r["id_time_offsets_seconds"]
    assert o["tolerance"] == 2.0 and o["not_comparable"] == 0
    assert o["test_mode_posts_included"] is True
    everything = sorted(offsets)
    assert o["all"] == {"count": 5, "min": -0.25, "p1": -0.25, "p5": -0.25, "p50": 0.0,
                        "p95": 0.731, "p99": 0.731, "max": 0.731, "negative": 1,
                        "beyond_tolerance": 0}
    assert o["all"]["min"] == everything[0] and o["all"]["max"] == everything[-1]
    assert o["publication"]["count"] == 4 and o["edit"] == {
        "count": 1, "min": 0.4, "p1": 0.4, "p5": 0.4, "p50": 0.4, "p95": 0.4, "p99": 0.4,
        "max": 0.4, "negative": 0, "beyond_tolerance": 0}
    code, out = run(h.path, capsys=capsys)
    assert code == 0 and out.splitlines()[-1] == "RESULT: PASS"
    assert "every line passes: YES" in out and "posts: 4 read, 1 the same version again" in out
    never_a_value(out + json.dumps(r), h, lines)


def test_a_failing_line_is_named_by_its_number_and_code_and_every_line_is_judged(tmp_path,
                                                                                capsys):
    """The first failing line's number and code, then every failing line by code; a line whose
    time is off its id's by more than the tolerance is in the offsets too (negative: it looks
    younger than it is)."""
    h = Handoff(tmp_path / "collector")
    good = post_line(snowflake(T, 1), T, T + timedelta(seconds=2), text=TEXTS[0])
    late = post_line(snowflake(T - timedelta(seconds=95), 2), T, T + timedelta(seconds=2),
                     text=TEXTS[1])  # the receipt time written as the publication
    h.append(event_line("START", at="a", test=False), good)
    h.append_raw(b'{"kind": "POST",\n')
    h.append(late, {"kind": "READING", "seq": 1})
    code, r = report(h.path, capsys=capsys)
    assert code == 1 and r["result"] == "FAIL" and r["every_line_passes"] is False
    assert r["first_failing_line"] == {"line": 3, "code": "NOT_JSON"}
    assert r["failing_lines_by_code"] == {"NOT_JSON": 1, "ID_TIME_MISMATCH:post_id": 1,
                                          "UNKNOWN_KIND": 1}
    assert r["lines_by_kind"]["NOT_A_DELIVERY_LINE"] == 2 and r["lines_by_kind"]["POST"] == 2
    assert r["posts"]["read"] == 1
    o = r["id_time_offsets_seconds"]["all"]
    assert (o["count"], o["min"], o["negative"], o["beyond_tolerance"]) == (2, -95.0, 1, 1)
    code, out = run(h.path, capsys=capsys)
    assert "every line passes: NO; first failing line 3, code NOT_JSON" in out
    never_a_value(out, h, [good, late])


def _stop_of_the_source(tmp_path: Path, h: Handoff, rehearsal: bool) -> dict | None:
    store = RuntimeStore(tmp_path / "state" / "runtime.sqlite3")
    src = DeliveryFileSource(h.path, store, expected_author_id=AUTHOR, rehearsal=rehearsal)
    for _ in range(2):
        try:
            for p in src.poll():
                src.commit(p)
        except SourceError:
            pass
    stops = [e["detail"] for e in store.events() if e["event"] == DELIVERY_SOURCE_STOPPED]
    return {"line": stops[0]["line"], "code": stops[0]["code"]} if stops else None


@pytest.mark.parametrize("rehearsal", [False, True])
@pytest.mark.parametrize("case", ["good", "not JSON", "a test-mode run", "the same id again",
                                  "a START without its flag", "a text too long",
                                  "an unknown kind", "the collector's heartbeat",
                                  "an ended test-mode run"])
def test_the_preflight_finds_the_line_the_source_stops_at(tmp_path, capsys, case, rehearsal):
    """The source's own parser: on each invented file the preflight's first failing line and code
    are exactly where and why ``DeliveryFileSource`` stops (or both pass)."""
    h = Handoff(tmp_path / "collector")
    one = post_line(snowflake(T, 1), T, T + timedelta(seconds=2), text=TEXTS[0])
    two = post_line(snowflake(T + timedelta(seconds=9), 2), T + timedelta(seconds=9),
                    T + timedelta(seconds=11), text=TEXTS[1])
    h.append(event_line("START", at="a", test=False), one)
    if case == "not JSON":
        h.append_raw(b"{\n")
    elif case == "a test-mode run":
        h.append(event_line("STOP", at="b", code="X"), event_line("START", at="c", test=True))
    elif case == "the same id again":
        h.append({**one, "text": TEXTS[2]})
    elif case == "a START without its flag":
        h.append({k: v for k, v in event_line("START", at="d", test=False).items() if k != "test"})
    elif case == "a text too long":
        h.append({**two, "text": "x" * 20_001})
    elif case == "an unknown kind":
        h.append({"kind": "ALIVE?", "at": "e"})
    elif case == "the collector's heartbeat":
        h.append(event_line("ALIVE", at="f", polls=3))
    elif case == "an ended test-mode run":  # F2: read past, passing
        h.append(event_line("STOP", at="b", code="X"), event_line("START", at="c", test=True),
                 post_line(snowflake(T + timedelta(seconds=5), 7), T + timedelta(seconds=5),
                           T + timedelta(seconds=6), text=TEXTS[3]),
                 event_line("START", at="d", test=False))
    h.append(two)
    _, r = report(h.path, *(["--rehearsal"] if rehearsal else []), capsys=capsys)
    assert r["first_failing_line"] == _stop_of_the_source(tmp_path, h, rehearsal)
    assert r["every_line_passes"] is (r["first_failing_line"] is None)


def test_the_preflight_writes_nothing_and_changes_no_state(tmp_path, capsys):
    """Read-only: the file's folder made read-only (nothing could be written there anyway), every
    byte, mode and modification time of the folder and its files unchanged, and the only path the
    process opens in the whole run is the delivery file, read only."""
    h, _, _ = good_file(tmp_path / "collector")
    (h.folder / "record.jsonl").write_bytes(b'{"kind":"BASELINE"}\n')  # the review's, invented

    def snapshot() -> dict:
        out = {}
        for p in sorted([h.folder, *h.folder.rglob("*")]):
            st = os.lstat(p)
            out[str(p)] = (st.st_mode, st.st_size, st.st_mtime_ns,
                           p.read_bytes() if p.is_file() else None)
        return out

    os.chmod(h.folder, 0o500)
    try:
        before = snapshot()
        with opened_paths() as seen:
            assert run(h.path, capsys=capsys)[0] == 0
            assert report(h.path, "--rehearsal", capsys=capsys)[0] == 0
        assert snapshot() == before
    finally:
        os.chmod(h.folder, 0o700)
    assert seen and {(e, p) for e, p, _ in seen} == {("open", os.path.realpath(h.path))}
    assert not any(writes for _, _, writes in seen)


def test_a_file_over_the_cap_is_never_read(tmp_path, capsys, monkeypatch):
    h, _, _ = good_file(tmp_path / "collector")
    size = h.path.stat().st_size
    g = TOOL["preflight"].__globals__
    monkeypatch.setitem(g, "DELIVERY_MAX_FILE_BYTES", size - 1)
    reads = []
    monkeypatch.setitem(g, "read_private_file", lambda p: reads.append(p) or b"")
    code, r = report(h.path, capsys=capsys)
    assert (code, r["result"], r["code"]) == (1, "FAIL", "FILE_TOO_LARGE") and reads == []
    assert r["file"] == {"bytes": size, "cap_bytes": size - 1,
                         "percent_of_cap": round(100 * size / (size - 1), 3)}


def test_a_file_others_can_read_or_a_missing_file_is_refused(tmp_path, capsys):
    h, _, _ = good_file(tmp_path / "collector")
    os.chmod(h.path, 0o644)  # the owner-only rule, as the source's
    code, out = run(h.path, capsys=capsys)
    assert code == 2 and "RESULT: REFUSED code=NOT_PRIVATE" in out
    assert str(h.path) not in out
    code, r = report(tmp_path / "absent.jsonl", capsys=capsys)
    assert (code, r["result"], r["code"]) == (2, "REFUSED", "FILE_MISSING")


def test_a_test_mode_run_fails_unless_judged_as_a_rehearsal(tmp_path, capsys):
    h = Handoff(tmp_path / "collector")
    h.append(event_line("START", at=iso(T), test=True),
             post_line(snowflake(T, 1), T, T + timedelta(seconds=2), text=TEXTS[0]))
    code, r = report(h.path, capsys=capsys)
    assert code == 1 and r["first_failing_line"] == {"line": 2, "code": "COLLECTOR_TEST_MODE_POST"}
    assert r["collector_test_mode_runs"] == 1 and re.match(r"genuine", r["session"])
    code, r = report(h.path, "--rehearsal", capsys=capsys)
    assert code == 0 and r["session"] == "rehearsal" and r["posts"]["read"] == 1


def test_an_ended_test_mode_run_passes_and_is_counted_with_its_code(tmp_path, capsys):
    """F2: a test-mode run that has ended (a later START has test false) passes: its posts are
    counted apart with their code, as read past; its posts' offsets are counted (said so)."""
    h = Handoff(tmp_path / "collector")
    invented = post_line(snowflake(T, 1), T, T + timedelta(seconds=2), text=TEXTS[0])
    real = post_line(snowflake(T + timedelta(seconds=40), 2), T + timedelta(seconds=40),
                     T + timedelta(seconds=41), text=TEXTS[1])
    h.append(event_line("START", at=iso(T), test=True), invented,
             event_line("STOP", at=iso(T), code="MAX_POLLS"),
             event_line("START", at=iso(T), test=False), real)
    code, r = report(h.path, capsys=capsys)
    assert code == 0 and r["every_line_passes"] is True
    assert r["posts"]["read"] == 1 and r["posts"]["read_past"] == 1
    assert r["ended_test_mode_runs"] == {"runs": 1, "posts_read_past": 1,
                                         "code": "TEST_MODE_RUN_ENDED"}
    assert r["id_time_offsets_seconds"]["all"]["count"] == 2  # the test-mode post's included
    code, out = run(h.path, capsys=capsys)
    assert "ended test-mode runs: 1, their posts read past and passing: 1 (code " \
           "TEST_MODE_RUN_ENDED; never acted on)" in out
    assert "a test-mode run's posts included" in out
