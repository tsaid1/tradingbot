"""The partition of the test modules between the workflow's two jobs, checked statically (review
reply_5 on PR #120). The ``tests`` job runs every module without the site's packages; the
``hosted-tests`` job runs ``tests/test_hosted_*.py`` with them. So:

(a) a module NOT named ``test_hosted_*`` imports at module level nothing that needs the site:
    none of the site's packages, ``reviewer_web``, ``hosted_web_site``, a ``test_hosted_*`` module,
    ``require_the_site``, and no local helper that does (else the core job skips it whole and the
    hosted job never collects it: its tests run nowhere);
(b) in a ``test_hosted_*`` module no site package is imported, directly or through a local
    helper, before ``require_the_site()`` (or an import of a module that runs it) (else the core
    job fails with a collection ERROR).

This module imports none of them, and its name puts it in BOTH jobs. Its last test is the hosted
job's complement: where psycopg is installed, ``require_the_site()`` skips nothing, so no module
is skipped there for the site's reason."""
from __future__ import annotations

import ast
import importlib.util
from functools import cache
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
LOCAL = {p.stem: p for p in TESTS.glob("*.py")}
SITE = {"flask", "werkzeug", "psycopg", "psycopg_binary", "pgserver", "jinja2", "itsdangerous",
        "blinker", "markupsafe", "reviewer_web"}  # hosted/requirements.txt's, and the site's code
CHECKS = {"require_the_site"}


def _statements(body):
    """The module-level statements, in order (into the bodies of a module-level if, try, with)."""
    for stmt in body:
        if isinstance(stmt, (ast.If, ast.Try, ast.With)):
            yield from _statements(stmt.body)
            for handler in getattr(stmt, "handlers", ()):
                yield from _statements(handler.body)
            yield from _statements(getattr(stmt, "orelse", ()))
            yield from _statements(getattr(stmt, "finalbody", ()))
        else:
            yield stmt


SHAPES: dict[str, str] = {}  # name -> source: the checker's own test shapes


@cache
def _tree(name: str):
    text = SHAPES[name] if name in SHAPES else LOCAL[name].read_text(encoding="utf-8")
    return list(_statements(ast.parse(text).body))


def _imported(stmt) -> list[str]:
    if isinstance(stmt, ast.Import):
        return [a.name for a in stmt.names]
    if isinstance(stmt, ast.ImportFrom) and stmt.level == 0 and stmt.module:
        return [stmt.module]
    return []


def _is_check(stmt) -> bool:
    """``require_the_site()`` (or ``hosted_pg.require_the_site()``) called at module level."""
    if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)):
        return False
    f = stmt.value.func
    return (isinstance(f, ast.Name) and f.id in CHECKS) or (
        isinstance(f, ast.Attribute) and f.attr in CHECKS)


@cache
def hosted_profile(name: str) -> tuple[bool, str | None]:
    """(the module runs the check at module level, the first site import that comes before
    any check: ``module:line imports X``, through local helpers too)."""
    checked = False
    for stmt in _tree(name):
        if _is_check(stmt):
            checked = True
            continue
        for module in _imported(stmt):
            top = module.split(".")[0]
            if top in SITE and not checked:
                return checked, f"{name}.py:{stmt.lineno} imports {module}"
            if top in LOCAL and top != name:
                runs, bad = hosted_profile(top)
                if bad and not checked:
                    return checked, f"{name}.py:{stmt.lineno} imports {top}, where {bad}"
                checked = checked or runs
    return checked, None


@cache
def core_violation(name: str, seen: frozenset = frozenset()) -> str | None:
    """What makes a module unfit for the core job: anything at module level that needs the
    site, directly or through a local helper."""
    for stmt in _tree(name):
        where = f"{name}.py:{getattr(stmt, 'lineno', '?')}"
        if _is_check(stmt):
            return f"{where} runs require_the_site()"
        if isinstance(stmt, ast.ImportFrom) and any(a.name in CHECKS for a in stmt.names):
            return f"{where} imports require_the_site"
        for module in _imported(stmt):
            top = module.split(".")[0]
            if top in SITE or top == "hosted_web_site" or top.startswith("test_hosted_"):
                return f"{where} imports {module}"
            if top in LOCAL and top != name and top not in seen:
                bad = core_violation(top, seen | {name})
                if bad:
                    return f"{where} imports {top}, where {bad}"
    return None


def test_every_module_that_needs_the_site_is_named_hosted_and_checks_first():
    modules = sorted(n for n in LOCAL if n.startswith("test_"))
    hosted = [n for n in modules if n.startswith("test_hosted_")]
    assert len(hosted) >= 20 and len(modules) > 5 * len(hosted)  # (a plain glob, not empty)
    wrong = {n: core_violation(n) for n in modules if n not in hosted}
    wrong.update({n: hosted_profile(n)[1] for n in hosted})
    assert {n: why for n, why in wrong.items() if why} == {}


def test_the_rules_see_what_they_are_for():
    """The checker itself, on the two shapes that failed or hid: a site import above the check
    (the core job's collection ERROR at ``5307cdf``) and a core-named module that imports a hosted
    helper (skipped whole in the core job, never collected by the hosted one)."""
    SHAPES.update({
        "_late": "import psycopg\nfrom hosted_pg import require_the_site\nrequire_the_site()\n",
        "_early": "from hosted_pg import require_the_site\nrequire_the_site()\nimport psycopg\n",
        "_through": "import pytest\nfrom test_hosted_listed_owed import op\nimport psycopg\n",
        "_core": "import pytest\nfrom test_hosted_listed_owed import op\n",
        "_helper": "import json\nimport hosted_web_site\n"})
    for cached in (_tree, hosted_profile, core_violation):
        cached.cache_clear()
    try:
        assert hosted_profile("_late") == (False, "_late.py:1 imports psycopg")
        assert hosted_profile("_early") == (True, None)
        assert hosted_profile("_through") == (True, None)  # the helper runs the check first
        assert core_violation("_core") == "_core.py:2 imports test_hosted_listed_owed"
        assert core_violation("_helper") == "_helper.py:2 imports hosted_web_site"
        assert core_violation("test_adjudication_round4") is None
        assert hosted_profile("test_hosted_listed_round3") == (True, None)
        assert hosted_profile("test_hosted_listed_round4") == (True, None)
    finally:
        SHAPES.clear()
        for cached in (_tree, hosted_profile, core_violation):
            cached.cache_clear()


@pytest.mark.skipif(importlib.util.find_spec("psycopg") is None,
                    reason="the core job: there the hosted modules are meant to be skipped")
def test_where_the_site_is_installed_no_module_is_skipped_for_its_reason():
    """The hosted job's complement: every hosted module's skip for the site goes through
    ``hosted_pg.require_the_site()`` (rule b) or ``hosted_pg``'s own importorskip of psycopg and
    pgserver; here neither may skip."""
    import hosted_pg

    try:
        hosted_pg.require_the_site()
    except pytest.skip.Exception as exc:  # a partial installation: modules would be skipped
        pytest.fail(f"the site's packages are incomplete here: {exc}")
    for name in ("psycopg", "pgserver"):
        assert importlib.util.find_spec(name) is not None, name
