"""Record a paper-session build with its one SDK-present full suite, and check that build before
every stage. OFFLINE: it reads git, runs the suite (``record``) and reads where the SDK and the
order code are imported from; it opens no socket and imports no order code.

The owner's rule (1 December 2026, for paper-test-3): ONE recorded full suite with the broker SDK
importable, per unchanged session build, completed before the US market opens on the session day;
before every stage, the build checked against that record. The experiment script itself refuses
an order-capable stage of paper-test-3 without a passing check of the build it runs from.
docs/IBKR_PAPER_ORDERS.md, the paper-test-3 runbook, says where the log and the record live.

    python scripts/ibkr_paper_build_record.py record --log LOG --out RECORD
    python scripts/ibkr_paper_build_record.py check --record RECORD

``record`` (this script's own checkout is the one recorded): refuses unless the checkout is clean
(``current_build``: no tracked change, no untracked file, and no ignored file under ``src`` or
``scripts`` nor an ignored ``*.py`` at the root, from git's NUL-separated porcelain listing with
ignored files), and the SDK imports with the suite's environment. Then it RUNS the full suite
itself (``SUITE_ARGS`` with this interpreter, in the checkout, ``TRADINGBOT_BLOCK_IBAPI``,
``PYTEST_ADDOPTS`` and ``PYTEST_PLUGINS`` removed from the environment, ``PYTHONPATH`` the
checkout's ``src``, no bytecode written), its output into LOG (a new file outside the checkout),
and checks the checkout again: clean, same commit and tree. A run that did not exit 0, whose last
line reports a failure, an error, a deselected test or no passed test, or after which the
checkout changed, is not recorded. RECORD (a new file, never over an existing one) holds the
commit, its tree, the checkout, the Python and ``ibapi`` versions, where ``tradingbot`` was
imported from, the command, the exact last line, the counts, the log's SHA-256, and when the
suite started and completed.

``check``: exit 0 and "BUILD OK ..." only when RECORD reads and ``check_record`` finds nothing:
this checkout is the recorded one, clean (as above), at the recorded commit and tree; the log is
still there with its recorded hash; this Python and this ``ibapi`` are the recorded ones;
``tradingbot`` is imported from the recorded checkout's ``src``; and the suite completed after the
previous regular session's close and before today's open (``session_window``). Anything else:
exit 2 and every reason. A changed build needs a new suite and a new record.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib
import importlib.util
import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")
MARKET_OPEN = time(9, 30)
MARKET_CLOSE = time(16, 0)  # a regular session's close; an early close only makes the rule stricter
REPO = Path(__file__).resolve().parents[1]
FORMAT = 2
# The full suite, as the runbook gives it, run with ``sys.executable`` in the checkout.
SUITE_ARGS = ("-m", "pytest", "tests", "docs/research/g0_x_probe", "-o", "addopts=", "-q",
              "-p", "no:cacheprovider")
SDK_MODULE = "ibapi"  # the broker SDK whose version is recorded and checked
BLOCK_SDK = "TRADINGBOT_BLOCK_IBAPI"  # tests/conftest.py: makes the SDK unimportable in the suite
# pytest reads these from the environment (``-o addopts=`` does not neutralise them): an exported
# "-k ..." or "--deselect ..." would make a partial run look like the full suite
PYTEST_ENV = ("PYTEST_ADDOPTS", "PYTEST_PLUGINS")
CODE_DIRS = ("src/", "scripts/")  # an ignored file here could be imported by a stage: refused
_COUNT = re.compile(r"\b(\d+) (passed|failed|skipped|errors?|xfailed|xpassed|warnings?|"
                    r"deselected|rerun)\b")
_BAD = re.compile(r"\b(\d+ (failed|errors?)|no tests ran|interrupted)\b", re.IGNORECASE)
_PROBE = ("import importlib, importlib.util, json, sys\n"
          "sdk = importlib.import_module(sys.argv[1])\n"
          "spec = importlib.util.find_spec('tradingbot')\n"
          "print(json.dumps({'python': sys.version, 'python_executable': sys.executable,\n"
          "                  'ibapi_version': str(sdk.__version__),\n"
          "                  'tradingbot_origin': None if spec is None else spec.origin}))\n")


class BuildRefused(RuntimeError):
    pass


def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                         check=False)
    if out.returncode != 0:
        raise BuildRefused(f"git {' '.join(args)} failed: {out.stderr.strip()}")
    return out.stdout


def _code_path(path: str) -> bool:
    """An ignored path that counts: under ``src`` or ``scripts``, or a ``*.py`` file at the
    repository's root (a ``conftest.py`` there changes the suite's own result)."""
    return path.startswith(CODE_DIRS) or ("/" not in path and path.endswith(".py"))


def current_build(repo: Path) -> dict:
    """The checkout as git reports it: commit, tree, and every path that is not clean. The
    porcelain listing includes ignored files (``--ignored``) and is read NUL-separated (``-z``:
    a path is never quoted, so an unusual name cannot hide); an ignored path counts when
    ``_code_path`` says so (a bytecode cache, an extension module or a stray ``.pyc`` under
    ``src`` or ``scripts`` can be imported instead of the reviewed source); an ignored path
    elsewhere does not."""
    dirty = []
    entries = iter(_git(repo, "status", "--porcelain", "-z", "--ignored",
                        "--untracked-files=all").split("\0"))
    for entry in entries:
        if not entry:
            continue
        status, path = entry[:2], entry[3:]
        if set(status) & {"R", "C"}:  # a rename or a copy: its original path is the next field
            entry += f" (from {next(entries, '')})"
        if status == "!!" and not _code_path(path):
            continue
        dirty.append(entry)
    return {"commit": _git(repo, "rev-parse", "HEAD").strip(),
            "tree": _git(repo, "rev-parse", "HEAD^{tree}").strip(), "dirty": dirty}


def suite_last_line(text: str) -> str:
    lines = [line.strip().strip("=").strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else ""


def suite_counts(line: str) -> dict[str, int]:
    """The counts of a pytest summary line ("8621 passed, 1 skipped in 1189.61s")."""
    out: dict[str, int] = {}
    for n, what in _COUNT.findall(line or ""):
        key = {"error": "errors", "warning": "warnings"}.get(what, what)
        out[key] = out.get(key, 0) + int(n)
    return out


def suite_passed(line: str) -> bool:
    """A full suite that passed: at least one passed test, no failure or error, and no test
    deselected (a deselected test means the run was not the full suite)."""
    counts = suite_counts(line)
    return (counts.get("passed", 0) > 0 and not counts.get("failed")
            and not counts.get("errors") and not counts.get("deselected")
            and not _BAD.search(line or ""))


def suite_env(repo: Path) -> dict[str, str]:
    """The suite's environment: this one, with the SDK block and ``PYTEST_ENV`` removed, the
    checkout's ``src`` as the only ``PYTHONPATH``, and no bytecode written (the checkout stays
    clean)."""
    env = {k: v for k, v in os.environ.items() if k != BLOCK_SDK and k not in PYTEST_ENV}
    env["PYTHONPATH"] = str(repo / "src")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def suite_command(repo: Path) -> str:
    unset = " ".join(f"-u {k}" for k in (BLOCK_SDK, *PYTEST_ENV))
    return (f"cd {repo} && env {unset} PYTHONPATH={repo / 'src'} "
            f"PYTHONDONTWRITEBYTECODE=1 {sys.executable} {' '.join(SUITE_ARGS)}")


def probe(repo: Path, env: dict[str, str]) -> dict:
    """Python, the SDK's version and where ``tradingbot`` is found, as the suite's interpreter
    and environment see them. Raises ``BuildRefused`` when the SDK cannot be imported."""
    out = subprocess.run([sys.executable, "-c", _PROBE, SDK_MODULE], capture_output=True,
                         text=True, cwd=repo, env=env, check=False)
    if out.returncode != 0:
        tail = (out.stderr.strip().splitlines() or ["no output"])[-1]
        raise BuildRefused(f"the SDK ({SDK_MODULE}) cannot be imported for the suite: {tail}")
    return json.loads(out.stdout.strip().splitlines()[-1])


def runtime_facts() -> dict:
    """The same facts in THIS process: its Python, the SDK it imports and the ``tradingbot`` it
    imports (``find_spec`` returns the imported module's own spec once it is imported, and
    otherwise finds it without running it). The SDK's version: ``None`` when it cannot be
    imported."""
    try:
        sdk_version = str(importlib.import_module(SDK_MODULE).__version__)
    except Exception:  # noqa: BLE001 - not importable: the check refuses
        sdk_version = None
    spec = importlib.util.find_spec("tradingbot")
    return {"python": sys.version, "python_executable": sys.executable,
            "ibapi_version": sdk_version,
            "tradingbot_origin": None if spec is None else spec.origin}


def _inside(path: str | None, folder: Path) -> bool:
    if not path:
        return False
    try:
        Path(path).resolve().relative_to(folder.resolve())
        return True
    except ValueError:
        return False


def make_record(repo: Path, log: Path, *, clock=lambda: datetime.now(UTC)) -> dict:
    """RUN the full suite in ``repo`` and return the record, or raise ``BuildRefused``. ``log``
    must be a new file outside the checkout."""
    if _inside(str(log), repo):
        raise BuildRefused(f"the log {log} is inside the checkout: it would make it dirty")
    if log.exists():
        raise BuildRefused(f"the log {log} exists; a new run gets a new log")
    before = current_build(repo)
    if before["dirty"]:
        raise BuildRefused(f"the checkout is not clean before the suite: {before['dirty'][:5]}")
    env = suite_env(repo)
    facts = probe(repo, env)
    if not _inside(facts["tradingbot_origin"], repo / "src"):
        raise BuildRefused(f"the suite would import tradingbot from {facts['tradingbot_origin']},"
                           f" not from {repo / 'src'}")
    started = clock()
    with open(log, "xb") as fh:
        run = subprocess.run([sys.executable, *SUITE_ARGS], cwd=repo, env=env, stdout=fh,
                             stderr=subprocess.STDOUT, check=False)
    completed = clock()
    raw = log.read_bytes()
    line = suite_last_line(raw.decode("utf-8", "replace"))
    if run.returncode != 0 or not suite_passed(line):
        raise BuildRefused(f"the suite did not pass (exit {run.returncode}): {line!r}")
    after = current_build(repo)
    if after["dirty"]:
        raise BuildRefused(f"the checkout is not clean after the suite: {after['dirty'][:5]}")
    if (after["commit"], after["tree"]) != (before["commit"], before["tree"]):
        raise BuildRefused("the checkout's commit or tree changed during the suite")
    return {"format": FORMAT, "commit": before["commit"], "tree": before["tree"],
            "checkout": str(repo.resolve()), "clean_before": True, "clean_after": True,
            **facts,
            "suite_command": suite_command(repo), "suite_returncode": run.returncode,
            "suite_last_line": line, "suite_counts": suite_counts(line),
            "suite_log": str(log.resolve()), "suite_log_sha256": hashlib.sha256(raw).hexdigest(),
            "suite_started_at": started.astimezone(UTC).isoformat(timespec="seconds"),
            "suite_completed_at": completed.astimezone(UTC).isoformat(timespec="seconds"),
            "suite_completed_at_new_york": completed.astimezone(NEW_YORK).isoformat(
                timespec="seconds")}


def session_window(at: datetime) -> tuple[datetime, datetime]:
    """THE ONE DATE RULE: a record counts for the session of ``at``'s New York date only when its
    suite completed after the previous regular session's close and before that day's open.
    Without a network: the previous session is the previous weekday (Monday's is Friday's), its
    close 16:00 New York; the open 09:30 New York. A market holiday is not known here: counting
    it as a session day only moves the start of the window later, never earlier (stricter);
    the runbook asks the owner to check the session day itself is a trading day."""
    day = at.astimezone(NEW_YORK).date()
    prev = day - timedelta(days=1)
    while prev.weekday() >= 5:  # Saturday, Sunday
        prev -= timedelta(days=1)
    return (datetime.combine(prev, MARKET_CLOSE, tzinfo=NEW_YORK),
            datetime.combine(day, MARKET_OPEN, tzinfo=NEW_YORK))


def check_record(record: dict, repo: Path, at: datetime, runtime: dict) -> list[str]:
    """Every reason the build may not run a stage now (``runtime``: ``runtime_facts`` of the
    process that will run it); empty: it may."""
    problems = []
    try:
        build = current_build(repo)
    except BuildRefused as exc:
        return [str(exc)]
    if record.get("format") != FORMAT:
        problems.append(f"the record is not of format {FORMAT} (made by an older helper?)")
    if str(repo.resolve()) != record.get("checkout"):
        problems.append(f"this checkout {repo.resolve()} is not the recorded "
                        f"{record.get('checkout')}")
    if build["dirty"]:
        problems.append(f"the checkout is not clean: {build['dirty'][:5]}")
    for key in ("commit", "tree"):
        if build[key] != record.get(key):
            problems.append(f"{key} {build[key]} is not the recorded {record.get(key)}")
    if not suite_passed(record.get("suite_last_line", "")) or record.get("suite_returncode") != 0:
        problems.append(f"the recorded suite did not pass: {record.get('suite_last_line')!r}")
    log = Path(record.get("suite_log") or "")
    if not record.get("suite_log") or not log.is_file():
        problems.append(f"the saved suite log {record.get('suite_log')} is missing")
    elif hashlib.sha256(log.read_bytes()).hexdigest() != record.get("suite_log_sha256"):
        problems.append("the saved suite log no longer has the recorded hash")
    for key, what in (("python", "Python"), ("python_executable", "Python interpreter"),
                      ("ibapi_version", "ibapi version")):
        if runtime.get(key) is None or runtime.get(key) != record.get(key):
            problems.append(f"this {what} {runtime.get(key)!r} is not the recorded "
                            f"{record.get(key)!r}")
    checkout = Path(record.get("checkout") or "/nonexistent")
    if not _inside(runtime.get("tradingbot_origin"), checkout / "src"):
        problems.append(f"tradingbot is imported from {runtime.get('tradingbot_origin')}, not "
                        f"from the recorded checkout's {checkout / 'src'}")
    try:
        completed = datetime.fromisoformat(record["suite_completed_at"])
    except (KeyError, TypeError, ValueError):
        return [*problems, "the record has no readable completion time"]
    if completed.tzinfo is None:
        return [*problems, "the record's completion time has no time zone"]
    start, opened = session_window(at)
    if not start < completed < opened or completed > at:
        problems.append(
            f"the suite completed {completed.astimezone(NEW_YORK):%Y-%m-%d %H:%M %Z}, not after "
            f"the previous session's close ({start:%Y-%m-%d %H:%M %Z}) and before today's open "
            f"({opened:%Y-%m-%d %H:%M %Z})")
    return problems


def read_record(path: Path) -> dict:
    try:
        record = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise BuildRefused(f"no readable record at {path} ({exc})") from exc
    if not isinstance(record, dict):
        raise BuildRefused(f"the record {path} is not a JSON object")
    return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="action", required=True)
    rec = sub.add_parser("record")
    rec.add_argument("--log", required=True, help="a new file outside the checkout")
    rec.add_argument("--out", required=True, help="the record, a new file")
    chk = sub.add_parser("check")
    chk.add_argument("--record", required=True)
    args = parser.parse_args(argv)
    if args.action == "record":
        out = Path(args.out)
        if out.exists():
            print(f"refused: {out} exists; a new build gets a new record file", file=sys.stderr)
            return 2
        if _inside(str(out), REPO):
            print(f"refused: {out} is inside the checkout", file=sys.stderr)
            return 2
        try:
            record = make_record(REPO, Path(args.log))
            fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except (BuildRefused, OSError) as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 2
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps(record, indent=2, sort_keys=True) + "\n")
        print(f"recorded {record['commit']} (tree {record['tree']}), completed "
              f"{record['suite_completed_at_new_york']}: {record['suite_last_line']}")
        return 0
    try:
        record = read_record(Path(args.record))
    except BuildRefused as exc:
        print(f"BUILD REFUSED: {exc}", file=sys.stderr)
        return 2
    problems = check_record(record, REPO, datetime.now(UTC), runtime_facts())
    if problems:
        print("BUILD REFUSED: " + "; ".join(problems), file=sys.stderr)
        return 2
    print(f"BUILD OK: {record['commit']} tree {record['tree']} clean; suite completed "
          f"{record['suite_completed_at_new_york']}: {record['suite_last_line']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
