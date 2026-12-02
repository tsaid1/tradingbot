"""``scripts/tb_operator.py`` and a paper session's state (correction round 1, the independent
review's section 1 and its (d) list). SDK-free: the script run as an operator runs it (subprocess),
on invented configs; no session, no socket.

The operator tool has no paper mode, and its queue is applied by the RUNNING service, paper mode
included: a queue created and fed from a mock config sharing a paper session's state directory
would act on the paper session's state. So the tool refuses a paper config, and any config whose
state directory a paper session used (a paper-marked store), before it creates a queue, queues a
request or applies one.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_r2p_locks import OWNER_MAPPING, PAPER_MAPPING, _raw

from tradingbot.runtime.app import PAPER_MARKER
from tradingbot.runtime.store import RuntimeStore

REPO = Path(__file__).resolve().parents[1]
ENV = {**os.environ, "PYTHONPATH": str(REPO / "src"), "PYTHONDONTWRITEBYTECODE": "1"}


def toml_file(raw: dict, path: Path) -> Path:
    lines = [f"{k} = {json.dumps(v)}" for k, v in raw.items() if not isinstance(v, dict)]
    for table, values in raw.items():
        if isinstance(values, dict):
            lines.append(f"[{table}]")
            lines += [f"{k} = {json.dumps(v)}" for k, v in values.items()]
    path.write_text("\n".join(lines) + "\n")
    return path


def operator(cfg: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "scripts/tb_operator.py", "--config", str(cfg), *args],
                          check=False, capture_output=True, text=True, env=ENV, cwd=REPO,
                          timeout=120)


@pytest.mark.parametrize("cmd", [["init"], ["list"], ["history"], ["apply"],
                                 ["ack", "1", "SIGNAL_HOLD", "--note", "n", "--confirm", "c"]])
def test_a_mock_config_on_a_paper_sessions_state_directory_is_refused(tmp_path, cmd):
    raw = _raw(tmp_path, mapping=OWNER_MAPPING)
    state = Path(raw["paths"]["state_dir"])
    state.mkdir(parents=True)
    RuntimeStore(state / "runtime.sqlite3").put(PAPER_MARKER, True, datetime.now(UTC))
    out = operator(toml_file(raw, tmp_path / "runtime.toml"), *cmd)
    assert out.returncode == 2 and "was used by a paper session" in out.stderr, out
    assert not (state / "operator.sqlite3").exists()  # no queue was created


def test_a_paper_config_is_refused(tmp_path):
    raw = _raw(tmp_path, "paper", PAPER_MAPPING)
    out = operator(toml_file(raw, tmp_path / "runtime.toml"), "init")
    assert out.returncode == 2 and "does not run in paper mode" in out.stderr, out
    assert not (Path(raw["paths"]["state_dir"]) / "operator.sqlite3").exists()


def test_a_mock_state_directory_is_unaffected(tmp_path):
    raw = _raw(tmp_path, mapping=OWNER_MAPPING)
    out = operator(toml_file(raw, tmp_path / "runtime.toml"), "init")
    assert out.returncode == 0, out.stderr
    assert (Path(raw["paths"]["state_dir"]) / "operator.sqlite3").exists()
