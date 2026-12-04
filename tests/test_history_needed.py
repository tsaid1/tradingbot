"""``_history.missing``: a test that needs a commit the checkout lacks FAILS under GitHub Actions and
is skipped anywhere else (both branches, without git or the network)."""
from __future__ import annotations

import pytest
from _history import missing


def outcome(what: str) -> tuple[str, str]:
    """(the outcome ``missing`` raised, its message): caught here, so that a skip where a
    failure is due cannot itself make this test a skip."""
    try:
        missing(what)
    except pytest.fail.Exception as exc:
        return "failed", str(exc)
    except pytest.skip.Exception as exc:
        return "skipped", str(exc)
    return "none", ""


def test_a_missing_commit_fails_under_github_actions(monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    kind, message = outcome("the commit 0000000")
    assert kind == "failed" and message.startswith(
        "the commit 0000000 is not in this checkout: the workflow must fetch")


@pytest.mark.parametrize("value", [None, "", "false"])
def test_and_is_skipped_anywhere_else(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    else:
        monkeypatch.setenv("GITHUB_ACTIONS", value)
    assert outcome("the commit 0000000") == ("skipped",
                                             "the commit 0000000 is not in this checkout")
