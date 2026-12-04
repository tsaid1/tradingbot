"""A test that needs a commit of the repository's history (``git show <commit>:<path>``).

Where the commit is absent: under GitHub Actions (``GITHUB_ACTIONS=true``) the test FAILS, since the
workflow fetches the whole history and a return to a shallow clone must not hide the test again;
anywhere else (a shallow or partial local clone) it is skipped, as before."""
from __future__ import annotations

import os

import pytest


def missing(what: str):
    """End the test: ``what`` (for example "the commit ad53ad9") is not in this checkout."""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        pytest.fail(f"{what} is not in this checkout: the workflow must fetch the whole history "
                    "(actions/checkout with fetch-depth: 0)")
    pytest.skip(f"{what} is not in this checkout")
