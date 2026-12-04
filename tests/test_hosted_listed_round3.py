"""Round 3 of the explicit list (orchestration/reviews/api/explicit-list/reply_3.md), the parts
with the operator tool and an embedded Postgres, on the invented rehearsal folder: one rule for the
owner's identity (G1), ``held-digest`` read-only by construction (G4), ``verify`` checking every
row's list, the store's side of the marker rule, and the accounting's labels."""
from __future__ import annotations

import re

import pytest
from hosted_pg import require_the_site

# FIRST, before any import of the site's packages: where they are missing this skips the
# module; an import above it makes the module a collection ERROR that fails the core job.
require_the_site()

import psycopg
from hosted_pg import dsn  # noqa: F401 - fixtures
from psycopg import sql
from test_hosted_admin import cli  # noqa: F401 - fixture
from test_hosted_listed_owed import FOLDER, cutover, hosted, op, raise_, reveal, unpaste  # noqa: F401

from tradingbot.runtime import adjudication as A


def _sql(op, statement: str, *values) -> None:  # noqa: F811
    with psycopg.connect(op.dsn, autocommit=True) as conn:
        conn.execute(statement, values)


# ------------------------------------------------------------------ G1


def test_sync_reviewers_binds_the_owner_row_to_the_approver_page_s_owner(op):  # noqa: F811
    """While a list is offered, the site's OWNER-REVIEWER is the identity whose readings unhide a
    listed form on the approver page (``A.owner_reviewer``), or no row is written."""
    cutover(op)
    raise_(op)
    out = op.run("sync-reviewers", "--demo")
    assert "OWNER-REVIEWER: the approver page's owner identity (the reviewers file's one " \
           "local REVIEWER entry)\n" in out
    path = op.base / "reviewers.toml"
    path.write_text(path.read_text() + '\n[[reviewer]]\nlogin = "Helper.Local"\nname = "Helper"\n'
                    'role = "REVIEWER"\naccess = "FULL"\n')  # a second local reviewer
    assert A.owner_reviewer(A.load_reviewers(path)) is None  # the page hides every listed form
    held = {r.alias: (r.login, r.listed_sequences) for r in op.store.reviewers()}
    assert op.run("sync-reviewers", "--demo", code=2).endswith(
        "refused: OWNER_REVIEWER_ENTRY_NOT_ONE\n")  # as before: two local entries, none named
    assert op.run("sync-reviewers", "--demo", "--owner-entry", "3", code=2).endswith(
        "refused: OWNER_ENTRY_IS_NOT_THE_APPROVER_PAGE_S\n")  # the new rule
    assert op.run("sync-reviewers", "--demo", "--owner-entry", "1", code=2).endswith(
        "refused: OWNER_ENTRY_IS_A_REMOTE_REVIEWER_S\n")  # an '@' entry is never the owner
    assert {r.alias: (r.login, r.listed_sequences) for r in op.store.reviewers()} == held
    # Without a list, --owner-entry binds the row as before (nothing to unhide).
    unpaste(op.base)
    out = op.run("sync-reviewers", "--demo", "--owner-entry", "3")
    assert "approver page's owner identity" not in out and "OWNER-REVIEWER: id" in out


# ------------------------------------------------------------------ G4


def test_held_digest_runs_in_a_read_only_transaction(op, monkeypatch):  # noqa: F811
    op.run("init-db", "--preview")
    op.run("publish-bundle", "--demo", op.base)
    _full, files, media = op.cli.subset(op.base, 5)
    first_alone = op.cli.C.digest(files, media)
    seen = []
    real = op.cli.S.AdminStore.active_held_digest

    def spy(self, *, demo):
        with self.connection() as conn:
            seen.append(conn.execute("SHOW transaction_read_only").fetchone()[0])
        return real(self, demo=demo)

    monkeypatch.setattr(op.cli.S.AdminStore, "active_held_digest", spy)
    assert "stored digest: as expected" in op.run("held-digest", "--demo", "--expect",
                                                   first_alone)
    assert seen == ["on"]  # the command's own connection: READ ONLY by construction
    with psycopg.connect(op.dsn) as conn:  # while the server's default is not
        assert conn.execute("SHOW transaction_read_only").fetchone()[0] == "off"
    monkeypatch.setattr(op.cli.S.AdminStore, "active_held_digest", real)
    # Under the server's read-only default nothing it does (the store's setup, the connection)
    # writes: it still answers; a write is refused there, so the default is in force.
    with psycopg.connect(op.dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("ALTER DATABASE {} SET default_transaction_read_only = on").format(
            sql.Identifier(conn.info.dbname)))
    assert "stored digest: as expected" in op.run("held-digest", "--demo", "--expect",
                                                   first_alone)
    assert op.run("publish-bundle", "--demo", op.base, code=2).endswith(
        "refused: DATABASE_ReadOnlySqlTransaction\n")


# ------------------------------------------------------------------ verify: every row's list


def test_verify_checks_every_row_s_list_against_the_local_sets(op):  # noqa: F811
    cutover(op)
    raise_(op)
    listed = op.info["listed"]
    out = op.run("verify")
    assert re.search(r"^reviewer rows' lists against the local sets and the publication: "
                     r"\d+ row\(s\), PASS$", out, re.MULTILINE) and "verify: PASS" in out
    _sql(op, "UPDATE reviewer SET listed_sequences = %s WHERE alias = 'REMOTE-1'",
         [*listed, "scs04"])  # a DESIGN id on a row
    out = op.run("verify", code=1)
    assert "  ROW_LIST_REFUSED REMOTE-1 LISTED_SEQUENCE_IS_DESIGN\n" in out
    _sql(op, "UPDATE reviewer SET listed_sequences = %s WHERE alias = 'REMOTE-1'",
         ["scs02", *listed])  # a CHECK id the publication does not carry
    out = op.run("verify", code=1)
    assert "  ROW_LIST_NOT_PUBLISHED REMOTE-1\n" in out
    _sql(op, "UPDATE reviewer SET listed_sequences = %s WHERE alias = 'REMOTE-1'", listed)
    assert "verify: PASS" in op.run("verify")
    _sql(op, "UPDATE bundle SET listed_sequences = %s WHERE active AND is_demo",
         [*listed, "scs04"])  # the publication's own list
    out = op.run("verify", code=1)
    assert "the publication's list is refused by the local sets (LISTED_SEQUENCE_IS_DESIGN)" in out


# ------------------------------------------------------------------ the marker rule, on the store


def test_not_blind_on_the_store_only_after_the_reveal(op):  # noqa: F811
    cutover(op)
    raise_(op)
    with pytest.raises(A.AdjudicationError, match="^NOT_BLIND_WITHOUT_A_REVEAL$"):
        hosted(op, "REMOTE-2", "s06a", A.AFTER_REVEAL, blind=False)
    reveal(op, "REMOTE-2", "s06a")
    assert hosted(op, "REMOTE-2", "s06a", A.AFTER_REVEAL, blind=False)["blind"] is False


# ------------------------------------------------------------------ the accounting's labels


def test_the_accounting_says_what_new_means_and_what_it_does_not_count(op):  # noqa: F811
    out = op.run("publish-bundle", "--demo", op.base, "--check-only", "--listed",
                 op.base / FOLDER.LIST_FILE)
    assert "\n  files' bytes (manifest, sequences, items, posts; new: the size difference, not " \
           "bytes added) | " in out
    assert re.search(r"^id-level changes, in no row above: the listed sequences' post_refs "
                     r"\(sequences file\) \| forms of the first 5 whose published row changes \(an "
                     r"idea_ref that now names a published form, not its sequence\): 0$", out,
                     re.MULTILINE)
