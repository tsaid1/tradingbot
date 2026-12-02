"""THE BUILD RECORD on the runtime path (correction round 1, the independent review's section 8,
item 5 of 10 (c)): ``runtime.paper.build_broker`` runs the adapter's check
(``scripts/ibkr_paper_build_record.py``, ``check_record``) for paper-runtime-1's OWN record before
any order session is built; a record of paper-test-3 never serves; mock and shadow never read one;
``scripts/run_service.py`` writes no bytecode. Offline: a throwaway git checkout in the test's
temporary folder with its own tiny suite and a stand-in SDK module (as the adapter's own tests of
the experiment script); no socket, no session. Requires the real ``ibapi`` (the order session's
module is imported before the check). Invented data only."""
from __future__ import annotations

import ast
import json
import os
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

pytest.importorskip("ibapi")

from test_ibkr_paper_build_record import PASSING, SDK_VERSION, _git
from test_ibkr_paper_build_record import runtime as runtime_of

from tradingbot.runtime import paper as P

ROOT = Path(__file__).resolve().parents[1]
ACCOUNT = "DU9990001"  # synthetic


class Reached(Exception):
    """The check passed: the order session was the next thing built (and is not, here)."""


def reached(cfg):
    raise Reached(cfg.experiment.name)


def never(cfg):  # pragma: no cover - must not be reached
    raise AssertionError("a session was built")


def order_config(tmp_path: Path, experiment: str = P.EXPERIMENT_NAME) -> Path:
    """An INVENTED private order config naming ``experiment`` (never the owner's file)."""
    state = tmp_path / "orders-state"
    state.mkdir(mode=0o700, exist_ok=True)
    p = tmp_path / f"orders-{experiment}.toml"
    p.write_text("\n".join([
        'mode = "paper"', 'host = "127.0.0.1"', "port = 7497", "client_id = 7",
        f'account = "{ACCOUNT}"', 'tws_profile_ini = "/Users/someone/Jts/jts.ini"',
        'tws_os_user = "someone"', 'read_only_check = "config-read"',
        f'orders = "{experiment}"', f'state_dir = "{state}"']) + "\n")
    os.chmod(p, 0o600)
    return p


@pytest.fixture
def helper(monkeypatch):
    h = P._build_record()
    monkeypatch.setattr(h, "SUITE_ARGS", ("-m", "pytest", "tests", "-o", "addopts=", "-q",
                                          "-p", "no:cacheprovider"))
    monkeypatch.setattr(h, "SDK_MODULE", "fake_sdk")
    monkeypatch.setenv("TRADINGBOT_BLOCK_IBAPI", "1")
    return h


@pytest.fixture
def repo(tmp_path):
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
    return r


def recorded(helper, repo, tmp_path, monkeypatch, experiment=P.EXPERIMENT_NAME) -> dict:
    """The throwaway checkout's suite run and recorded, the record put in ``experiment``'s own
    evidence directory; the check made to run from that checkout in this process."""
    from tradingbot.ibkr_orders.config import load_order_config
    from tradingbot.ibkr_orders.counter import JOURNAL_DIR

    rec = helper.make_record(repo, tmp_path / "suite.log",
                             clock=lambda: datetime.now(UTC) - timedelta(minutes=1))
    cfg = load_order_config(order_config(tmp_path))
    folder = cfg.state_dir / JOURNAL_DIR / f"{experiment}.evidence"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"build-{rec['commit']}.json").write_text(json.dumps(rec))
    monkeypatch.setattr(helper, "REPO", repo)
    monkeypatch.setattr(helper, "session_window", lambda at: (
        datetime.now(UTC) - timedelta(hours=1), datetime.now(UTC) + timedelta(hours=1)))
    return rec


def test_paper_mode_is_refused_without_this_experiments_record_before_any_session(tmp_path):
    with pytest.raises(P.PaperStartRefused, match="BUILD REFUSED: no readable record"):
        P.build_broker(order_config(tmp_path), state_dir=tmp_path / "state",
                       session_factory=never)


def test_paper_mode_runs_only_from_the_recorded_build(helper, repo, tmp_path, monkeypatch):
    rec = recorded(helper, repo, tmp_path, monkeypatch)
    cfg = order_config(tmp_path)
    # this process imports tradingbot from the worktree, not from the recorded checkout
    with pytest.raises(P.PaperStartRefused, match="tradingbot is imported from"):
        P.build_broker(cfg, state_dir=tmp_path / "state", session_factory=never)
    monkeypatch.setattr(helper, "runtime_facts", lambda: runtime_of(repo))
    with pytest.raises(Reached, match=P.EXPERIMENT_NAME):  # the check passed: the session next
        P.build_broker(cfg, state_dir=tmp_path / "state", session_factory=reached)
    from tradingbot.ibkr_orders.config import load_order_config
    assert P.build_record_path(load_order_config(cfg), rec["commit"]).is_file()
    shutil.copy(repo / ".gitignore", repo / "src" / "stray.pyc")  # an ignored file under src
    with pytest.raises(P.PaperStartRefused, match="not clean"):
        P.build_broker(cfg, state_dir=tmp_path / "state", session_factory=never)


def test_a_paper_test_3_record_of_the_same_commit_does_not_serve(helper, repo, tmp_path,
                                                                 monkeypatch):
    recorded(helper, repo, tmp_path, monkeypatch, experiment="paper-test-3")
    monkeypatch.setattr(helper, "runtime_facts", lambda: runtime_of(repo))
    with pytest.raises(P.PaperStartRefused, match="BUILD REFUSED: no readable record"):
        P.build_broker(order_config(tmp_path), state_dir=tmp_path / "state",
                       session_factory=never)


def test_the_record_path_is_paper_runtime_1s_own():
    from types import SimpleNamespace
    cfg = SimpleNamespace(state_dir=Path("/state"))
    assert P.build_record_path(cfg, "abc") == Path(
        "/state/ibkr_paper_orders/paper-runtime-1.evidence/build-abc.json")


def test_only_the_paper_assembly_checks_a_build_and_mock_mode_never_does(tmp_path, monkeypatch):
    """The check is called by ``runtime.paper.build_broker`` only; a mock service is built without
    reading any record."""
    calls = []
    for p in (ROOT / "src" / "tradingbot").rglob("*.py"):
        tree = ast.parse(p.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                for c in ast.walk(node):
                    if isinstance(c, ast.Call) and getattr(c.func, "id", None) == "build_problem":
                        calls.append((p.relative_to(ROOT).as_posix(), node.name))
    assert calls == [("src/tradingbot/runtime/paper.py", "build_broker")]
    from test_r2p_locks import OWNER_MAPPING, _raw

    from tradingbot.runtime.app import build_service
    from tradingbot.runtime.config import parse_config
    monkeypatch.setattr(P, "build_problem", never)
    service = build_service(parse_config(_raw(tmp_path, mapping=OWNER_MAPPING), base=tmp_path))
    try:
        assert service.config.mode == "mock"
    finally:
        service.close()


def test_the_service_script_writes_no_bytecode_before_importing_the_product():
    tree = ast.parse((ROOT / "scripts" / "run_service.py").read_text())
    body = [n for n in tree.body if not isinstance(n, ast.Expr)]
    first_product = next(i for i, n in enumerate(body) if isinstance(n, ast.ImportFrom)
                         and (n.module or "").startswith("tradingbot"))
    assigns = [i for i, n in enumerate(body) if isinstance(n, ast.Assign)
               and ast.unparse(n) == "sys.dont_write_bytecode = True"]
    assert assigns and assigns[0] < first_product


def test_every_paper_start_runs_the_check_for_paper_runtime_1(tmp_path):
    from r2p_harness import PaperRun
    with PaperRun(tmp_path) as run:
        assert run.build_checks == [P.EXPERIMENT_NAME]
        run.restart()
        assert run.build_checks == [P.EXPERIMENT_NAME] * 2
