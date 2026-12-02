"""The build-record helper (``scripts/ibkr_paper_build_record.py``): one recorded SDK-present full
suite per unchanged session build, run by the helper itself and checked before every stage; and
the experiment script's refusal of a paper-test-3 order stage without a passing check. Offline: a
throwaway git checkout in the test's temporary folder with its own tiny suite and a stand-in SDK
module; no socket. Invented data only."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
# 2026-12-04 is a Friday; New York is UTC-5 in December
BEFORE_OPEN = datetime(2026, 12, 4, 13, 0, tzinfo=UTC)  # Friday 08:00 New York
DURING = datetime(2026, 12, 4, 17, 45, tzinfo=UTC)  # Friday 12:45 New York
EVENING_BEFORE = datetime(2026, 12, 3, 23, 0, tzinfo=UTC)  # Thursday 18:00 New York
SDK_VERSION = "9.9-test"  # the stand-in SDK's version


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


B = _load("ibkr_paper_build_record")


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@example.invalid",
                    "-c", "user.name=t", "-c", "commit.gpgsign=false", *args],
                   check=True, capture_output=True)


PASSING = '''import os


def test_the_suite_runs_with_the_sdk_unblocked_and_writes_nothing():
    assert os.environ.get("TRADINGBOT_BLOCK_IBAPI") is None
    assert os.environ["PYTHONDONTWRITEBYTECODE"] == "1"
    assert os.environ["PYTHONPATH"].endswith("src")
'''


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A clean checkout with a tiny suite, a ``tradingbot`` package and a stand-in SDK."""
    r = tmp_path / "checkout"
    for rel, text in (("src/tradingbot/__init__.py", ""),
                      ("src/fake_sdk/__init__.py", f'__version__ = "{SDK_VERSION}"\n'),
                      ("tests/test_ok.py", PASSING),
                      (".gitignore", "__pycache__/\n*.py[cod]\n*.so\n.cache/\n")):
        (r / rel).parent.mkdir(parents=True, exist_ok=True)
        (r / rel).write_text(text)
    _git(r, "init", "-q")
    _git(r, "add", "-A")
    _git(r, "commit", "-q", "-m", "one")
    monkeypatch.setattr(B, "SUITE_ARGS", ("-m", "pytest", "tests", "-o", "addopts=", "-q",
                                          "-p", "no:cacheprovider"))
    monkeypatch.setattr(B, "SDK_MODULE", "fake_sdk")
    monkeypatch.setenv("TRADINGBOT_BLOCK_IBAPI", "1")  # as the offline suite has it
    return r


def runtime(repo, **over):
    """The facts of a process that runs a stage from ``repo`` (as ``runtime_facts`` reads them)."""
    return {"python": sys.version, "python_executable": sys.executable,
            "ibapi_version": SDK_VERSION,
            "tradingbot_origin": str(repo / "src" / "tradingbot" / "__init__.py"), **over}


def record(repo, tmp_path, at=EVENING_BEFORE, name="suite.log"):
    return B.make_record(repo, tmp_path / name, clock=lambda: at)


# --- record: the helper runs the suite itself ----------------------------------------------------
def test_record_runs_the_suite_itself_and_check_accepts_the_build(repo, tmp_path):
    rec = record(repo, tmp_path)
    assert rec["suite_returncode"] == 0 and rec["suite_counts"] == {"passed": 1}
    assert rec["suite_last_line"].startswith("1 passed")
    assert rec["ibapi_version"] == SDK_VERSION and rec["python"] == sys.version
    assert rec["python_executable"] == sys.executable
    assert rec["tradingbot_origin"] == str((repo / "src/tradingbot/__init__.py").resolve())
    assert rec["checkout"] == str(repo.resolve()) and len(rec["commit"]) == 40
    assert "env -u TRADINGBOT_BLOCK_IBAPI" in rec["suite_command"]
    log = Path(rec["suite_log"])
    assert log.is_file() and B.hashlib.sha256(log.read_bytes()).hexdigest() == \
        rec["suite_log_sha256"]
    assert rec["suite_completed_at_new_york"].startswith("2026-12-03T18:00")
    for at in (BEFORE_OPEN, DURING):  # completed the evening before: valid all session day
        assert B.check_record(rec, repo, at, runtime(repo)) == []
    assert B.current_build(repo)["dirty"] == []  # the suite left the checkout clean


def test_a_failing_or_empty_suite_is_never_recorded(repo, tmp_path):
    (repo / "tests" / "test_bad.py").write_text("def test_bad():\n    assert False\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "bad")
    with pytest.raises(B.BuildRefused, match="did not pass"):
        record(repo, tmp_path)
    (repo / "tests" / "test_bad.py").unlink()
    (repo / "tests" / "test_ok.py").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "empty")
    with pytest.raises(B.BuildRefused, match="did not pass"):
        record(repo, tmp_path, name="empty.log")


def test_pytest_options_from_the_environment_never_shorten_the_recorded_suite(
        repo, tmp_path, monkeypatch):
    """The review's B3 residual: an exported PYTEST_ADDOPTS ("--deselect", "-k") or
    PYTEST_PLUGINS is removed from the suite's environment (``-o addopts=`` does not neutralise
    them), so the full suite runs; and a run whose summary shows a deselected test is neither
    recorded nor accepted by check."""
    (repo / "tests" / "test_two.py").write_text("def test_two():\n    pass\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "two")
    monkeypatch.setenv("PYTEST_ADDOPTS", "--deselect tests/test_two.py::test_two")
    monkeypatch.setenv("PYTEST_PLUGINS", "no_such_plugin_for_this_test")  # would stop pytest
    env = B.suite_env(repo)
    assert "PYTEST_ADDOPTS" not in env and "PYTEST_PLUGINS" not in env
    rec = record(repo, tmp_path)
    assert rec["suite_counts"] == {"passed": 2}, rec["suite_last_line"]
    assert "-u PYTEST_ADDOPTS -u PYTEST_PLUGINS" in rec["suite_command"]
    # a run that deselected a test is not the full suite: not recorded, not accepted
    monkeypatch.setattr(B, "SUITE_ARGS",
                        (*B.SUITE_ARGS, "--deselect", "tests/test_two.py::test_two"))
    with pytest.raises(B.BuildRefused, match="did not pass.*1 deselected"):
        record(repo, tmp_path, name="deselected.log")
    assert not B.suite_passed("1 passed, 1 deselected in 0.01s")
    assert B.check_record({**rec, "suite_last_line": "2 passed, 1 deselected in 0.02s"}, repo,
                          BEFORE_OPEN, runtime(repo))


def test_a_suite_that_cannot_import_the_sdk_is_never_run(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(B, "SDK_MODULE", "absent_sdk_for_this_test")
    with pytest.raises(B.BuildRefused, match="cannot be imported"):
        record(repo, tmp_path)
    assert not (tmp_path / "suite.log").exists()


@pytest.mark.parametrize("where", ["tracked change", "untracked file", "ignored file under src",
                                   "ignored bytecode under src", "ignored file under scripts"])
def test_a_dirty_checkout_is_neither_recorded_nor_checked(repo, tmp_path, where):
    rec = record(repo, tmp_path)
    path = {"tracked change": "src/tradingbot/__init__.py", "untracked file": "notes.txt",
            "ignored file under src": "src/tradingbot/speedup.cpython-312-darwin.so",
            "ignored bytecode under src": "src/tradingbot/__pycache__/x.cpython-312.pyc",
            "ignored file under scripts": "scripts/old.pyc"}[where]
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text("changed\n")
    assert any("not clean" in p for p in B.check_record(rec, repo, BEFORE_OPEN, runtime(repo)))
    with pytest.raises(B.BuildRefused, match="not clean before"):
        record(repo, tmp_path, name="again.log")


@pytest.mark.parametrize("path", [
    "src/tradingbot/my speedup.cpython-312-darwin.so",  # porcelain v1 would quote these names
    "src/tradingbot/naïve.so", 'scripts/odd"name.pyc',
    "conftest.py", "sitecustomize.py"])  # an ignored *.py at the root: it can alter the suite
def test_an_ignored_code_file_counts_whatever_its_name_and_at_the_root(repo, tmp_path, path):
    """The review's B3 minor points: git's porcelain listing is read with -z (a quoted path no
    longer slips past the src/scripts test), and an ignored *.py at the repository's root (a
    conftest.py there changes the suite's own result) counts like one under src or scripts."""
    (repo / ".gitignore").write_text((repo / ".gitignore").read_text() + "/*.py\n")
    _git(repo, "commit", "-q", "-am", "root python files ignored")
    rec = record(repo, tmp_path)
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text("changed\n")
    build = B.current_build(repo)
    assert build["dirty"] == [f"!! {path}"], build["dirty"]
    assert any("not clean" in p for p in B.check_record(rec, repo, BEFORE_OPEN, runtime(repo)))
    with pytest.raises(B.BuildRefused, match="not clean before"):
        record(repo, tmp_path, name="again.log")


def test_a_rename_is_dirty_and_names_both_paths(repo):
    _git(repo, "mv", "tests/test_ok.py", "tests/test ok.py")
    assert B.current_build(repo)["dirty"] == ["R  tests/test ok.py (from tests/test_ok.py)"]


def test_an_ignored_file_outside_the_code_does_not_count(repo, tmp_path):
    (repo / "notes.log").write_text("x\n")  # ignored, at the root, not Python
    (repo / ".gitignore").write_text((repo / ".gitignore").read_text() + "*.log\n")
    _git(repo, "commit", "-q", "-am", "logs ignored")
    (repo / ".cache").mkdir()
    (repo / ".cache" / "x").write_text("x\n")
    rec = record(repo, tmp_path)
    assert B.check_record(rec, repo, BEFORE_OPEN, runtime(repo)) == []


def test_a_suite_that_dirties_the_checkout_is_not_recorded(repo, tmp_path):
    (repo / "tests" / "test_writes.py").write_text(
        "from pathlib import Path\n\n\ndef test_writes():\n"
        "    Path(__file__).with_name('left_behind.txt').write_text('x')\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "writes")
    with pytest.raises(B.BuildRefused, match="not clean after"):
        record(repo, tmp_path)


def test_the_log_is_a_new_file_outside_the_checkout(repo, tmp_path):
    with pytest.raises(B.BuildRefused, match="inside the checkout"):
        B.make_record(repo, repo / "suite.log", clock=lambda: EVENING_BEFORE)
    (tmp_path / "old.log").write_text("x")
    with pytest.raises(B.BuildRefused, match="exists"):
        B.make_record(repo, tmp_path / "old.log", clock=lambda: EVENING_BEFORE)


# --- check: what it refuses -----------------------------------------------------------------------
def test_another_commit_needs_a_new_record(repo, tmp_path):
    rec = record(repo, tmp_path)
    (repo / "src/tradingbot/__init__.py").write_text("# two\n")
    _git(repo, "commit", "-q", "-am", "two")
    problems = B.check_record(rec, repo, BEFORE_OPEN, runtime(repo))
    assert any(p.startswith("commit") for p in problems)
    assert any(p.startswith("tree") for p in problems)


def test_another_checkout_of_the_same_commit_is_refused(repo, tmp_path):
    rec = record(repo, tmp_path)
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(repo), str(other)], check=True,
                   capture_output=True)
    problems = B.check_record(rec, other, BEFORE_OPEN, runtime(other))
    assert any("is not the recorded" in p and "checkout" in p for p in problems)
    assert any("tradingbot is imported from" in p for p in problems)


def test_a_missing_or_changed_log_is_refused(repo, tmp_path):
    rec = record(repo, tmp_path)
    log = Path(rec["suite_log"])
    log.write_text(log.read_text() + "edited\n")
    assert any("hash" in p for p in B.check_record(rec, repo, BEFORE_OPEN, runtime(repo)))
    log.unlink()
    assert any("missing" in p for p in B.check_record(rec, repo, BEFORE_OPEN, runtime(repo)))
    assert any("missing" in p for p in B.check_record({**rec, "suite_log": ""}, repo,
                                                       BEFORE_OPEN, runtime(repo)))


@pytest.mark.parametrize("over", [
    {"python": "3.13.0 (another build)"}, {"python_executable": "/elsewhere/bin/python"},
    {"ibapi_version": "1053.0"}, {"ibapi_version": None}, {"python": None}], ids=str)
def test_another_python_or_sdk_is_refused(repo, tmp_path, over):
    rec = record(repo, tmp_path)
    problems = B.check_record(rec, repo, BEFORE_OPEN, runtime(repo, **over))
    assert len(problems) == 1 and "is not the recorded" in problems[0], problems


@pytest.mark.parametrize("origin", ["/elsewhere/src/tradingbot/__init__.py", None,
                                    "{repo}/tests/tradingbot/__init__.py"])
def test_tradingbot_imported_from_elsewhere_is_refused(repo, tmp_path, origin):
    rec = record(repo, tmp_path)
    origin = origin and origin.format(repo=repo)
    problems = B.check_record(rec, repo, BEFORE_OPEN, runtime(repo, tradingbot_origin=origin))
    assert problems and all("tradingbot is imported from" in p for p in problems)


def test_a_record_that_did_not_pass_or_is_not_this_format_is_refused(repo, tmp_path):
    rec = record(repo, tmp_path)
    for bad in ({"suite_last_line": "1 failed, 2 passed"}, {"suite_returncode": 1},
                {"format": 1}, {"suite_completed_at": "x"}, {"suite_completed_at": None},
                {"suite_completed_at": "2026-12-03T18:00:00"}):
        assert B.check_record({**rec, **bad}, repo, BEFORE_OPEN, runtime(repo)), bad


# --- the one date rule ----------------------------------------------------------------------------
NY = B.NEW_YORK


@pytest.mark.parametrize(("completed", "session_day_at", "ok"), [
    (datetime(2026, 12, 3, 18, 0, tzinfo=NY), BEFORE_OPEN, True),  # the evening before
    (datetime(2026, 12, 4, 9, 29, tzinfo=NY), DURING, True),  # the morning of
    (datetime(2026, 12, 3, 16, 0, tzinfo=NY), BEFORE_OPEN, False),  # AT the previous close
    (datetime(2026, 12, 3, 15, 0, tzinfo=NY), BEFORE_OPEN, False),  # during the previous session
    (datetime(2026, 11, 27, 18, 0, tzinfo=NY), BEFORE_OPEN, False),  # a week old
    (datetime(2026, 12, 4, 9, 30, tzinfo=NY), DURING, False),  # at the open
    (datetime(2026, 12, 4, 10, 0, tzinfo=NY), DURING, False),  # after the open
    (datetime(2026, 12, 4, 18, 0, tzinfo=NY), DURING, False),  # in the future
    (datetime(2026, 12, 4, 9, 0, tzinfo=NY), BEFORE_OPEN, False),  # later than now, before the open
    # Monday's session: the previous one is Friday's; the weekend counts
    (datetime(2026, 12, 4, 17, 0, tzinfo=NY), datetime(2026, 12, 7, 13, 0, tzinfo=UTC), True),
    (datetime(2026, 12, 6, 20, 0, tzinfo=NY), datetime(2026, 12, 7, 13, 0, tzinfo=UTC), True),
    (datetime(2026, 12, 4, 15, 0, tzinfo=NY), datetime(2026, 12, 7, 13, 0, tzinfo=UTC), False),
])
def test_the_one_date_rule(repo, tmp_path, completed, session_day_at, ok):
    rec = record(repo, tmp_path)
    rec = {**rec, "suite_completed_at": completed.astimezone(UTC).isoformat()}
    problems = B.check_record(rec, repo, session_day_at, runtime(repo))
    assert (problems == []) is ok, problems
    if not ok:
        assert len(problems) == 1 and "previous session's close" in problems[0]


def test_the_session_window_without_a_network():
    monday = datetime(2026, 12, 7, 13, 0, tzinfo=UTC)
    assert B.session_window(monday) == (datetime(2026, 12, 4, 16, 0, tzinfo=NY),
                                        datetime(2026, 12, 7, 9, 30, tzinfo=NY))
    friday = B.session_window(BEFORE_OPEN)
    assert friday == (datetime(2026, 12, 3, 16, 0, tzinfo=NY),
                      datetime(2026, 12, 4, 9, 30, tzinfo=NY))
    # summer time: the same New York wall clock
    july = B.session_window(datetime(2026, 7, 8, 12, 0, tzinfo=UTC))
    assert july[1].astimezone(UTC) == datetime(2026, 7, 8, 13, 30, tzinfo=UTC)


# --- the command line ------------------------------------------------------------------------------
@pytest.fixture
def no_network(monkeypatch):
    import socket

    def refuse(*a, **k):
        raise AssertionError("the helper must not open a socket")

    monkeypatch.setattr(socket.socket, "connect", refuse)


def test_the_command_line(repo, tmp_path, monkeypatch, capsys, no_network):
    monkeypatch.setattr(B, "REPO", repo)
    out, log = tmp_path / "build.json", tmp_path / "suite.log"
    assert B.main(["record", "--log", str(log), "--out", str(out)]) == 0
    rec = json.loads(out.read_text())
    assert rec["suite_counts"] == {"passed": 1} and oct(out.stat().st_mode)[-3:] == "600"
    assert B.main(["record", "--log", str(tmp_path / "2.log"), "--out", str(out)]) == 2
    assert B.main(["record", "--log", str(tmp_path / "3.log"),
                   "--out", str(repo / "inside.json")]) == 2
    assert B.main(["check", "--record", str(tmp_path / "absent.json")]) == 2
    # this test process imports tradingbot from the worktree, not from the throwaway checkout
    assert B.main(["check", "--record", str(out)]) == 2
    assert "tradingbot is imported from" in capsys.readouterr().err
    monkeypatch.setattr(B, "runtime_facts", lambda: runtime(repo))
    code = B.main(["check", "--record", str(out)])
    err = capsys.readouterr().err
    # recorded just now: valid only between the previous close and today's open in New York
    assert code == 0 or "previous session's close" in err


def test_runtime_facts_read_this_process():
    facts = B.runtime_facts()
    assert facts["python"] == sys.version and facts["python_executable"] == sys.executable
    assert facts["tradingbot_origin"].endswith(os.path.join("tradingbot", "__init__.py"))


# --- the experiment script refuses a paper-test-3 order stage without a passing check ------------
@pytest.fixture
def script(monkeypatch, no_network):
    pytest.importorskip("ibapi")
    return _load("ibkr_paper_experiment")


def _p3_config(tmp_path, experiment="paper-test-3"):
    from test_ibkr_paper_orders_pure import write_cfg
    root = tmp_path / "cfg"
    root.mkdir()
    return write_cfg(root, orders=experiment)


def test_only_paper_test_3s_order_stages_are_checked(script, tmp_path, monkeypatch):
    checked, ran = [], []
    monkeypatch.setattr(script, "build_check", lambda cfg: (checked.append(cfg), (None, ""))[1])
    monkeypatch.setattr(script, "run_stage", lambda stage, cfg: (ran.append(stage), (
        {"passed": False, "why_failed": "stub"}, tmp_path / "ev.json"))[1])
    assert script.P3_ORDER_STAGES == {"stage2-conditional-single", "stage3-conditional-bracket",
                                      "stage4-index-lifecycle"}
    for stage in script.ALL_STAGES + ("abort",):
        checked.clear()
        script.main([stage, "--config", "x"])
        assert bool(checked) is (stage in script.P3_ORDER_STAGES), stage
    assert len(ran) == len(script.ALL_STAGES) + 1


def test_an_order_stage_is_refused_without_a_record_before_connecting(script, tmp_path, capsys):
    path = _p3_config(tmp_path)
    for stage in sorted(script.P3_ORDER_STAGES):
        assert script.main([stage, "--config", str(path)]) == 2
        err = capsys.readouterr().err
        assert "refused (nothing was sent): BUILD REFUSED" in err and "no readable record" in err


def test_an_order_stage_runs_only_from_the_recorded_build(script, repo, tmp_path, monkeypatch,
                                                         capsys):
    from tradingbot.ibkr_orders.config import load_order_config
    from tradingbot.ibkr_orders.experiment import evidence_dir

    path = _p3_config(tmp_path)
    cfg = load_order_config(path)
    rec = record(repo, tmp_path, at=datetime.now(UTC) - timedelta(minutes=1))
    folder = evidence_dir(cfg)
    folder.mkdir(parents=True)
    (folder / f"build-{rec['commit']}.json").write_text(json.dumps(rec))
    monkeypatch.setattr(script.BUILD, "REPO", repo)
    monkeypatch.setattr(script.BUILD, "session_window", lambda at: (
        datetime.now(UTC) - timedelta(hours=1), datetime.now(UTC) + timedelta(hours=1)))
    ran = []
    monkeypatch.setattr(script, "run_stage", lambda stage, c: (ran.append(stage), (
        {"passed": True}, tmp_path / "ev.json"))[1])
    # this process imports tradingbot from the worktree, not from the recorded checkout
    assert script.main(["stage2-conditional-single", "--config", str(path)]) == 2
    assert "tradingbot is imported from" in capsys.readouterr().err and not ran
    monkeypatch.setattr(script.BUILD, "runtime_facts", lambda: runtime(repo))
    assert script.main(["stage2-conditional-single", "--config", str(path)]) == 0
    assert capsys.readouterr().out.startswith(f"build: OK {rec['commit']}")
    assert ran == ["stage2-conditional-single"]
    shutil.copy(repo / ".gitignore", repo / "src" / "stray.pyc")  # an ignored file under src
    assert script.main(["stage3-conditional-bracket", "--config", str(path)]) == 2
    assert "not clean" in capsys.readouterr().err and ran == ["stage2-conditional-single"]


def test_another_experiments_config_is_left_to_its_own_stage_order(script, tmp_path):
    path = _p3_config(tmp_path, experiment="paper-test-2")
    assert script.build_check(path) == (None, "")
