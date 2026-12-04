"""Round 4 of the explicit list (orchestration/reviews/api/explicit-list/reply_4.md), the part with
the operator tool and an embedded Postgres: the CHECK allow-list on the RESTRICTED-load paths of
``sync-reviewers`` and of ``verify``'s check of every row's list."""
from __future__ import annotations

import dataclasses

from hosted_pg import require_the_site

# FIRST, before any import of the site's packages: where they are missing this skips the
# module; an import above it makes the module a collection ERROR that fails the core job.
require_the_site()

from hosted_pg import dsn  # noqa: F401 - fixtures
from test_hosted_admin import cli  # noqa: F401 - fixture
from test_hosted_listed_owed import cutover, op, raise_  # noqa: F401 - op: a fixture

from tradingbot.runtime import adjudication as A


def _no_set_on_restricted_loads(monkeypatch, sequence_id: str) -> None:
    """Every RESTRICTED load in this process sees ``sequence_id`` without a set (the bundle id
    unchanged: rows and publication stay this folder's); FULL loads are untouched."""
    real = A.load_bundle

    def load(path, access):
        bundle = real(path, access)
        if access != A.RESTRICTED:
            return bundle
        return dataclasses.replace(bundle, sequences=[
            {**s, "set": None} if s["sequence_id"] == sequence_id else s
            for s in bundle.sequences])

    monkeypatch.setattr(A, "load_bundle", load)


def test_a_no_set_id_is_refused_by_sync_and_by_verify_per_row(op, monkeypatch):  # noqa: F811
    cutover(op)
    raise_(op)
    assert "verify: PASS" in op.run("verify")
    _no_set_on_restricted_loads(monkeypatch, "scs06")
    out = op.run("sync-reviewers", "--demo", code=2)  # the RESTRICTED load of sync-reviewers
    assert out.startswith("listed sequences by set: CHECK 5 | DESIGN 0 | no set 1 | inside the "
                          "first 5 0\n") and out.endswith("refused: LISTED_SEQUENCE_NOT_CHECK\n")
    out = op.run("verify", code=1)  # verify's per-row check (RESTRICTED)
    for alias in ("REMOTE-1", "REMOTE-2", "OWNER-REVIEWER"):  # the rows with the list
        assert f"  ROW_LIST_REFUSED {alias} LISTED_SEQUENCE_NOT_CHECK\n" in out
