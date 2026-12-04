"""THE DELIVERY-TO-PAPER PROOF as a test (DECIDED 76, 78; ``tests/dlv_proof.py``): the S&P 500
collector's ordinary handoff, on its fake delivery, into the paper runtime on the fake SDK session,
and the owner's comparison of the same next instruction after a clean run and after
crash-and-redelivery. Offline: no socket, no port, invented posts.

OPT-IN (the review of 1a02580, B1): the proof runs the private collector's code only when
``TRADINGBOT_SP500_TOOLS`` names its folder, and it needs the real ``ibapi``; a default run skips
it, saying why. THE GUARD's tests (every path a collector step would use must resolve under its
scratch root, or the step refuses before writing) run in every default run: they need neither the
SDK nor the private code (an invented stand-in collector, ``tests/dlv_handoff.py``)."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from dlv_handoff import stand_in_collector
from dlv_proof import (
    NOT_NAMED,
    PATH_REFUSED,
    REDUCE_TEXT,
    UNKNOWN_REFUSED,
    WRITE_REFUSED,
    find_tools,
    outside_root,
    run_proof,
)

TOOLS = find_tools()
PROOF = Path(__file__).resolve().parent / "dlv_proof.py"


# ================================================================== the guard (B1)


def test_the_guard_names_every_path_that_leaves_the_scratch_root(tmp_path):
    root = tmp_path / "root"
    (root / "private").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside)
    named = {"test": True, "private": root / "private", "not_yet": root / "private" / "new.jsonl",
             "root": root, "delivery": outside / "delivery.jsonl",
             "through_a_link": root / "link" / "delivery.jsonl",
             "dot_dot": root / "private" / ".." / ".." / "outside" / "state.json",
             "as_text": str(root / "config" / "collect.toml")}
    assert outside_root(root, named) == ["delivery", "through_a_link", "dot_dot"]
    assert outside_root(root, {k: named[k] for k in ("private", "not_yet", "root", "as_text")}) == []


def collector_step(tools: Path, root: Path, step: dict) -> subprocess.CompletedProcess:
    """One collector step of the proof, in its own process, as ``tests/dlv_proof.py`` runs it."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTHONPATH", "PYTEST_ADDOPTS", "PYTEST_PLUGINS")}
    env.update(SP500_FOLLOW_TEST_ROOT=str(root), TRADINGBOT_BLOCK_IBAPI="1",
               PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run([sys.executable, str(PROOF), "--collector", str(tools),
                           json.dumps(step)], cwd=root, env=env, capture_output=True, text=True,
                          check=False)


SETUP = {"cmd": "setup", "now": "2026-12-09T14:59:00+00:00"}
DELIVER = {"cmd": "deliver", "now": "2026-12-09T15:00:03+00:00"}


@pytest.mark.parametrize("case", ["its private folder elsewhere",
                                  "a symlink in the scratch root to elsewhere",
                                  "its setup's token file elsewhere"])
def test_a_collector_step_refuses_before_writing_when_a_path_leaves_the_scratch_root(tmp_path,
                                                                                     case):
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    kw = {}
    if case == "its private folder elsewhere":
        kw["private"] = outside / "private"
    elif case == "a symlink in the scratch root to elsewhere":
        (root / "private").symlink_to(outside)
    else:
        kw["token_file"] = outside / "tokens.json"
    tools = stand_in_collector(tmp_path / "collector", **kw)
    r = collector_step(tools, root, SETUP)
    assert r.returncode == 3, (r.stdout, r.stderr)
    assert r.stdout.startswith(PATH_REFUSED), r.stdout
    assert str(outside) not in r.stdout  # names only, never a path
    assert list(outside.iterdir()) == []  # nothing written where it points
    assert not any(p.name == "delivery.jsonl" for p in root.rglob("*"))  # no starting point
    if case != "its setup's token file elsewhere":  # refused before the setup ran at all
        assert sorted(p.name for p in root.iterdir()) == (
            ["private"] if case == "a symlink in the scratch root to elsewhere" else [])


def test_a_collector_step_inside_the_scratch_root_is_accepted(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    tools = stand_in_collector(tmp_path / "collector")
    for step, line in ((SETUP, "STAND_IN START_POINT written"), (DELIVER, "STAND_IN POST written")):
        r = collector_step(tools, root, step)
        assert r.returncode == 0 and line in r.stdout, (r.stdout, r.stderr)
    assert (root / "private" / "delivery.jsonl").read_text().splitlines() == [
        "STAND_IN START_POINT", "STAND_IN POST"]


# ================================================================== the backstop (the review of fa675df, round 2)

IMPORT_WRITES = {
    "a file written": ("Path({t!r}).write_text('x')", "open"),
    "a folder created": ("os.mkdir({t!r})", "os.mkdir"),
    "a file moved out of the root": (
        ("Path(os.environ['SP500_FOLLOW_TEST_ROOT'], 'f').write_text('x'); "
         "os.rename(os.path.join(os.environ['SP500_FOLLOW_TEST_ROOT'], 'f'), {t!r})"),
        "os.rename"),
    "a write the collector's own code catches": (
        "with __import__('contextlib').suppress(OSError): Path({t!r}).write_text('x')", "open"),
}


@pytest.mark.parametrize("case", list(IMPORT_WRITES))
def test_the_backstop_refuses_a_write_outside_the_root_from_the_collectors_import(tmp_path,
                                                                                  case):
    """The review of fa675df, round 2: some collector code (its import, ``paths()``, its setup)
    runs before the names can be checked. An audit hook installed before its first import
    refuses every write outside the scratch root, names the event (never the path) and fails
    the step, also when the collector's own code catches the refusal."""
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    code, event = IMPORT_WRITES[case]
    tools = stand_in_collector(tmp_path / "collector",
                               import_code=code.format(t=str(outside / "written")))
    r = collector_step(tools, root, SETUP)
    assert r.returncode == 3, (r.stdout, r.stderr)
    assert f"{WRITE_REFUSED} event={event}" in r.stdout, r.stdout
    assert str(outside) not in r.stdout + r.stderr
    assert list(outside.iterdir()) == []  # nothing written where it points
    assert not any(p.name == "delivery.jsonl" for p in root.rglob("*"))  # no starting point


def test_a_refused_write_the_collectors_setup_catches_still_fails_the_step(tmp_path):
    """A write refused during the collector's own setup (after every check of names) that its
    code catches and goes on from: the step still fails, and nothing is written there."""
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    code = IMPORT_WRITES["a write the collector's own code catches"][0]
    tools = stand_in_collector(tmp_path / "collector",
                               start_code=code.format(t=str(outside / "written")))
    r = collector_step(tools, root, SETUP)
    assert "STAND_IN START_POINT written" in r.stdout  # the collector's code went on
    assert r.returncode == 3, (r.stdout, r.stderr)
    assert f"{WRITE_REFUSED} event=open" in r.stdout and list(outside.iterdir()) == []


PROCESSES = {  # N7: every way the collector's Python code could start a process
    "a subprocess": ("__import__('subprocess').run(['/usr/bin/true'])", "subprocess.Popen"),
    "os.system": ("os.system('/usr/bin/true')", "os.system"),
    "an exec": ("os.execv('/usr/bin/true', ['true'])", "os.exec"),
    "a posix_spawn": ("os.posix_spawn('/usr/bin/true', ['true'], dict(os.environ))",
                      "os.posix_spawn"),
    "a spawn": ("os.spawnv(os.P_WAIT, '/usr/bin/true', ['true'])", "os.fork"),  # POSIX: forks
    "a fork": ("os.fork() or None", "os.fork"),
    "one the collector's own code catches": (
        ("with __import__('contextlib').suppress(OSError): "
         "__import__('subprocess').run(['/usr/bin/true'])"), "subprocess.Popen"),
}


@pytest.mark.parametrize("case", list(PROCESSES))
def test_the_backstop_refuses_every_process_the_collectors_code_would_start(tmp_path, case):
    """N7 (the review of d68dd24): a child process is not hooked, so the backstop refuses process
    creation itself (subprocess, os.system, exec, posix_spawn, spawn, fork), from the collector's
    import on, names the event and fails the step, also when its own code catches the refusal."""
    from dlv_proof import PROCESS_REFUSED

    root = tmp_path / "root"
    root.mkdir()
    code, event = PROCESSES[case]
    tools = stand_in_collector(tmp_path / "collector", import_code=code)
    r = collector_step(tools, root, SETUP)
    assert r.returncode == 3, (r.stdout, r.stderr)
    assert f"{PROCESS_REFUSED} event={event}" in r.stdout, r.stdout
    assert not any(p.name == "delivery.jsonl" for p in root.rglob("*"))  # no starting point


@pytest.mark.parametrize("missing", ["allowance_path", "token_file", "client_file"])
def test_a_setup_path_the_guard_cannot_find_refuses_the_step(tmp_path, missing):
    """The review of fa675df, round 2: a function or config key the guard expects but cannot
    find no longer skips its check silently; the step is refused before its starting point."""
    root = tmp_path / "root"
    root.mkdir()
    kw = {"no_allowance": True} if missing == "allowance_path" else {"drop_key": missing}
    tools = stand_in_collector(tmp_path / "collector", **kw)
    r = collector_step(tools, root, SETUP)
    assert r.returncode == 3, (r.stdout, r.stderr)
    assert r.stdout.startswith(f"{UNKNOWN_REFUSED} names={missing}"), r.stdout
    assert not any(p.name == "delivery.jsonl" for p in root.rglob("*"))


def test_the_collectors_folder_is_found_only_when_named(tmp_path, monkeypatch):
    monkeypatch.delenv("TRADINGBOT_SP500_TOOLS", raising=False)
    assert find_tools() is None  # never discovered from the repository's parents
    monkeypatch.setenv("TRADINGBOT_SP500_TOOLS", str(tmp_path))
    assert find_tools() is None  # a folder without the collector's code
    tools = stand_in_collector(tmp_path / "collector")
    monkeypatch.setenv("TRADINGBOT_SP500_TOOLS", str(tools))
    assert find_tools() == tools


# ================================================================== the proof (opt-in)


@pytest.mark.skipif(TOOLS is None, reason=NOT_NAMED)
def test_the_delivered_post_reaches_the_paper_runtime_and_a_redelivery_changes_nothing(tmp_path):
    pytest.importorskip("ibapi")
    from r2p_harness import CLOSE_TEXT, ENTRY_TEXT

    printed: list[str] = []
    ev = run_proof(tmp_path / "proof", TOOLS, say=printed.append)
    runs = ("A", "B", "CLEAN_CLOSE", "CLEAN_REDUCE", "REDELIVERED_REDUCE")
    opening = {ev[r]["steps"]["1"]["delivery"]["post_id"] for r in runs}
    assert len(opening) == 1  # the same invented opening post in every run
    for r in runs:
        steps = ev[r]["steps"]
        delivered, seen, journal = (steps["1"]["delivery"], steps["2"]["interpreter"],
                                    steps["2"]["journal"])
        # 1-2: one reader (the collector); its handoff's ids and times reach the runtime unchanged
        assert steps["2"]["equal"]
        assert delivered["post_id"] == seen["post_id"] == journal["post_id"]
        assert delivered["revision"] == seen["revision"] == journal["revision"] == 1
        assert journal["source_name"] == "sp500_delivery" and journal["duplicate"] == 0
        assert journal["provenance"] == "LIVE_API_USER_CONTEXT"
        assert journal["received_at"] != journal["published_at"]
        assert [(d["action"], d["status"]) for d in steps["2"]["decision"]] == [
            ("OPEN", "EXECUTED")]
        # 3: one share, two index-fired exits, protection confirmed from the echo
        assert steps["3"]["protection"] == ["CONFIRMED"] and steps["3"]["submissions"] == 3
        assert "BUY 1 SPY" in steps["3"]["frames"][0]
        assert "BELOW THE_POSTS_STOP" in steps["3"]["frames"][1]
        assert "ABOVE THE_POSTS_TARGET" in steps["3"]["frames"][2]
    # 4: flat and reconciled, nothing working, one share sold
    for r, submissions in (("A", 3), ("B", 4), ("CLEAN_CLOSE", 4)):
        flat = ev[r]["steps"]["4"]
        assert flat["ledger"] == [0] and flat["broker"] == 0 and not flat["working_at_broker"]
        assert flat["reconciliation_clean"] and flat["sold"] == 1
        assert flat["submissions"] == submissions
    # 5: redelivered across both restarts: the collector wrote nothing, the runtime ordered nothing
    for r in ("B", "REDELIVERED_REDUCE"):
        five = ev[r]["steps"]["5"]
        assert "duplicates_skipped=1" in five["collector_counts"]
        assert five["signals"] == [0, 1] and five["frames"] == 3 and five["journal"] == 3
        assert sum(1 for d in five["decisions"] if d["gate_decided_at"]) == 1
    # THE OWNER'S COMPARISON: every field equal, after a clean run and after crash-and-redelivery
    for kind in ("CLOSE", "REDUCE"):
        assert ev["comparison"][kind] and all(same for _, same in ev["comparison"][kind])
    close = ev["CLEAN_CLOSE"]["next"]["fields"]
    assert [a["action"] for a in close["the interpreter's reading"]] == ["CLOSE"]
    assert close["the quantity decided"] == 1 and close["the order frames it causes"] == 1
    assert close["the cancels it causes"] == 2 and close["the submissions it causes"] == 1
    reduce = ev["CLEAN_REDUCE"]["next"]["fields"]
    assert [(a["action"], a["fraction"]) for a in reduce["the interpreter's reading"]] == [
        ("REDUCE", "0.5")]
    # one share cannot be halved: held, nothing sent, the share kept and still protected
    assert reduce["the gateway's decision"] == [("REDUCE", "HOLD", ["NON_INTEGER_REDUCTION"])]
    assert reduce["the quantity decided"] == 0 and reduce["the order frames it causes"] == 0
    assert reduce["the cancels it causes"] == 0 and reduce["the submissions it causes"] == 0
    kept = reduce["the final position"]
    assert kept["ledger"] == [1] and kept["broker"] == 1 and kept["protection"] == ["CONFIRMED"]
    # the close's quote reads while the core executed it, each younger than the policy's limit
    for r in ("B", "CLEAN_CLOSE"):
        ages = ev[r]["read_ages_ms"]
        assert ages["ages_ms"] and max(ages["ages_ms"]) < ages["limit_ms"], ages
    assert ev["CLEAN_REDUCE"]["read_ages_ms"]["ages_ms"] == []  # held: the core executed nothing
    # what the proof printed: ids, times, codes and counts; never a post's text or a level
    text = "\n".join(printed)
    for post_text in (ENTRY_TEXT, CLOSE_TEXT, REDUCE_TEXT):
        assert post_text not in text
    for level in ("6650", "6700", "6800", "6950", "6649", "680.1", "680.12"):
        assert not re.search(rf"(?<![\d.]){re.escape(level)}(?![\d])", text), level
