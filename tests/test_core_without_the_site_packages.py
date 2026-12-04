"""A pin for the CORE environment (the workflow's ``tests`` job: none of the site's packages from
``hosted/requirements.txt``): there every ``tests/test_hosted_*.py`` module must be SKIPPED at
collection, never an ERROR. A module that imports one of those packages before
``hosted_pg.require_the_site()`` fails the whole core job (PR #120 at ``5307cdf``). Where the
site's packages are installed (the ``hosted-tests`` job) the pin has nothing to prove."""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(importlib.util.find_spec("psycopg") is not None,
                    reason="the site's packages are installed: the hosted job runs these modules")
def test_every_hosted_module_is_skipped_not_an_error_without_the_site_packages():
    modules = sorted(str(p.relative_to(REPO)) for p in (REPO / "tests").glob("test_hosted_*.py"))
    assert modules
    done = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-rs",
                           "-p", "no:cacheprovider", *modules], cwd=REPO, capture_output=True,
                          text=True, check=False)
    assert "ERROR" not in done.stdout and done.returncode in (0, 5), done.stdout[-3000:]
