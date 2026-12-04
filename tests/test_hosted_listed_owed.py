"""The tests the independent review of the explicit list owed before a preview rehearsal
(orchestration/reviews/api/explicit-list/reply_1.md section 7, under the names it gave them), on
the invented rehearsal folder (``scripts/hosted_listed_rehearsal_folder.py``) and an embedded
Postgres: the operator tool, the store, the site's page functions and the site itself through the
Flask test client."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from _history import missing as history_missing
from hosted_pg import REPO, dsn, fresh_database, require_the_site  # noqa: F401 - fixtures
from test_hosted_admin import cli  # noqa: F401 - fixture

from tradingbot.runtime import adjudication as A
from tradingbot.runtime import adjudication_rubric as R

require_the_site()


def _script(name: str):
    spec = importlib.util.spec_from_file_location(f"{name}_owed_tests",
                                                  REPO / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


FOLDER = _script("hosted_listed_rehearsal_folder")
SEED = _script("hosted_acceptance_seed")
LISTED = ["scs06", "scs14x", "scs22", "scs22x", "scs24", "scs29x"]
PREFIX_FORMS = ["s01a", "s02a", "s03a", "s05a", "s14a"]
ONE, TWO = "reviewer@example.invalid", "remote@example.invalid"


def paste(base: Path, listed) -> None:
    path = base / "reviewers.toml"
    path.write_text("additional_sequences = [" + ", ".join(f'"{s}"' for s in listed) + "]\n"
                    + path.read_text())


def unpaste(base: Path) -> None:
    path = base / "reviewers.toml"
    path.write_text(path.read_text().split("\n", 1)[1])


@pytest.fixture
def op(cli, dsn, tmp_path, monkeypatch, capsys):  # noqa: F811
    """The operator tool on the rehearsal folder and an embedded store (a preview)."""
    from reviewer_web.store import AdminStore

    base = tmp_path / "adjudication"
    info = FOLDER.write(base)
    keys = tmp_path / "keys"
    keys.mkdir(mode=0o700)
    (keys / "owner-address").write_text("owner.rehearsal@example.invalid\n")
    os.chmod(keys / "owner-address", 0o600)
    monkeypatch.setenv(cli.URL_ENV, dsn)
    monkeypatch.delenv(cli.UNPOOLED_ENV, raising=False)
    monkeypatch.setenv(A.DIR_ENV, str(base))
    monkeypatch.setenv(cli.OWNER_ADDRESS_ENV, str(keys / "owner-address"))

    def run(*argv, code=0) -> str:
        capsys.readouterr()
        got = cli.main([str(a) for a in argv])
        printed = "".join(capsys.readouterr())
        assert got == code, printed
        return printed

    return SimpleNamespace(base=base, info=info, run=run, cli=cli, dsn=dsn,
                           store=AdminStore(dsn))


def cutover(op) -> None:
    """The prefix's cutover, as production stands today."""
    for step in (("init-db", "--preview"), ("publish-bundle", "--demo", op.base),
                 ("sync-reviewers", "--demo"), ("sync-reviewers", "--test-identity", "TEST-1"),
                 ("import-log", "--cutover"), ("push-returns",)):
        op.run(*step)


def raise_(op) -> None:
    """The owner's paste, the publication with the list, the rows."""
    paste(op.base, op.info["listed"])
    op.run("publish-bundle", "--demo", op.base)
    op.run("sync-reviewers", "--demo")


def row_of(op, alias: str):
    return next(r for r in op.store.reviewers() if r.alias == alias)


def hosted(op, alias: str, item_id: str, phase: str, *, blind: bool = True, refers=True):
    """A save as the site makes it (``store.append`` of ``A.build_annotation``)."""
    row = row_of(op, alias)
    bundle, s = op.store.bundle_for(row), row.session()
    reading, verdicts, form = SEED._reading(bundle, item_id, after=phase == A.AFTER_REVEAL)

    def make(current):
        item = bundle.items[item_id]
        _d, checks, _c = A.check_reading(
            bundle, item, A.clean_reading(reading, item, bundle),
            revealed=phase == A.AFTER_REVEAL, records=current, login=s.login,
            flags=form["flags"], confidence=form["confidence"], notes=form["notes"])
        ind = A.latest_own_reading([r for r in current if r["phase"] == A.INDEPENDENT],
                                   item_id, bundle, s.login)
        return A.build_annotation(
            current, bundle, s, item_id=item_id, phase=phase, blind=blind, reading=reading,
            field_verdicts=verdicts, flags=form["flags"], confidence=form["confidence"],
            notes=form["notes"], refers_to=ind["seq"] if refers and blind and ind else None,
            acknowledged_warnings=checks.warnings)

    return op.store.append(row, make).records[-1]


def reveal(op, alias: str, item_id: str) -> None:
    row = row_of(op, alias)
    bundle, s = op.store.bundle_for(row), row.session()
    op.store.append(row, lambda current: A.build_system_shown(current, bundle, s, item_id))


def states(op, alias: str) -> dict:
    from reviewer_web import forms as F

    row = row_of(op, alias)
    return F.states(op.store.bundle_for(row), row.session(), op.store.records_of(row))


# ------------------------------------------------------------------ the operator tool


def test_check_only_with_listed_needs_no_database(op, monkeypatch, tmp_path):
    """No database address and every socket refused: the check-only prints the same lines; and in
    a fresh interpreter under an audit hook, not one socket event."""
    import socket

    listed = op.base / FOLDER.LIST_FILE
    argv = ("publish-bundle", "--demo", op.base, "--check-only", "--listed", listed)
    with_url = op.run(*argv)
    monkeypatch.delenv(op.cli.URL_ENV)

    def refuse(*_a, **_k):
        raise AssertionError("a socket was opened")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    assert op.run(*argv) == with_url and "checked only: nothing uploaded" in with_url
    runner = tmp_path / "audit.py"
    runner.write_text(
        "import sys, runpy\nevents = []\n"
        "sys.addaudithook(lambda e, a: events.append(e) if e.startswith('socket.') else None)\n"
        f"sys.argv = ['hosted_admin.py', *{[str(a) for a in argv]!r}]\n"
        "try:\n    runpy.run_path(%r, run_name='__main__')\nexcept SystemExit as x:\n"
        "    code = x.code\nprint('EXIT', code, 'SOCKET EVENTS', len(events))\n"
        % str(REPO / "scripts" / "hosted_admin.py"))
    env = {k: v for k, v in os.environ.items() if not k.startswith("HOSTED_")}
    env.update(PYTHONPATH=str(REPO / "src"), PYTHONDONTWRITEBYTECODE="1")
    done = subprocess.run([sys.executable, str(runner)], capture_output=True, text=True, env=env,
                          check=False)
    assert done.stdout.splitlines()[-1] == "EXIT 0 SOCKET EVENTS 0", done.stdout + done.stderr


def test_transfer_counts_equal_the_difference_of_the_two_cuts(op):
    """The cut's own sets (``cut.plan``) against the published bytes of each cut, read back as a
    bundle: offered items carry their context, stubs do not; posts with text are the own and
    earlier posts; posts named only are the targets; a stub's market code. And the folder does
    exercise each kind of context: an unlisted DESIGN sequence's own post, a sampled post, a
    quote's target."""
    from reviewer_web import cut as C

    scope = A.scope_of(5, op.info["listed"])
    full, before, after = C.cuts(op.base, 5, scope)
    for cut in (before, after):
        rows = [json.loads(x) for x in cut.files[2].decode().splitlines()]
        posts = [json.loads(x) for x in cut.files[3].decode().splitlines()]
        assert {r["item_id"] for r in rows if "context_refs" in r} == cut.plan.offered
        assert {r["item_id"] for r in rows if "context_refs" not in r} == cut.plan.stubs
        assert {r["item_id"] for r in rows if "context_refs" not in r and "ai" in r} == \
            cut.plan.market
        assert {p["post_ref"] for p in posts if p["text"]} == cut.plan.own | cut.plan.context
        assert {p["post_ref"] for p in posts if not p["text"]} == cut.plan.named
    new_context = after.plan.context - before.plan.context - before.plan.own
    assert {"s04", "p09"} <= new_context and "s07" in after.plan.named - before.plan.named
    lines = C.transfer_lines(full, scope, before, after)
    assert f"  earlier posts (time and text), all | {len(before.plan.context)} | " \
           f"{len(after.plan.context)} | {len(new_context)}" in lines


def test_a_stub_before_a_listed_form_carries_only_its_documented_keys(op):
    from reviewer_web import forms as F

    cutover(op)
    raise_(op)
    part = op.store.active_bundle()
    assert set(part.items["s29a"]) >= {"item_id", "kind", "post_ref", "slot"}
    with op.store.connection() as conn:
        items = bytes(conn.execute("SELECT items FROM bundle WHERE active AND is_demo")
                      .fetchone()[0]).decode()
    rows = {json.loads(x)["item_id"]: json.loads(x) for x in items.splitlines()}
    assert set(rows["s29a"]) == {"item_id", "kind", "post_ref", "slot", "order_in_sequence", "ai"}
    assert set(rows["s29a"]["ai"]) == {"family"}  # before the listed s29b: its market only
    assert set(rows["s24b"]) == {"item_id", "kind", "post_ref", "slot", "order_in_sequence"}
    row = row_of(op, "REMOTE-1")
    offered = F.scoped(op.store.bundle_for(row), row.session())
    assert "s29a" not in offered and "s24b" not in offered  # never a form: 404 on the site


# ------------------------------------------------------------------ the blind step


def test_no_blind_step_is_lost_for_a_reviewer_who_did_not_reveal(op):
    """REMOTE-2 never read the prefix: the listed s14b, on the post of the prefix's s14a, keeps
    its blind step, and s14a's reveal waits on it; REMOTE-1, who revealed s14a, has none."""
    from reviewer_web import forms as F

    cutover(op)
    raise_(op)
    two = states(op, "REMOTE-2")
    assert two["s14a"] == two["s14b"] == F.INDEPENDENT_DUE
    hosted(op, "REMOTE-2", "s14a", A.INDEPENDENT)
    assert states(op, "REMOTE-2")["s14a"] == F.REVEAL_PENDING  # waiting on s14b
    with pytest.raises(A.AdjudicationError, match="^BLIND_FIRST_PER_POST$"):
        hosted(op, "REMOTE-2", "s14a", A.AFTER_REVEAL)  # no reveal before s14b's own reading
    # The site: s14b shows the independent form, nothing of the system's, and a reading after
    # the reveal posted in its place (blind or not: the site sets the label) is refused.
    from hosted_web_site import Browser

    b = Browser(_Site(op)).sign_in("REMOTE-2")
    shown = b.open("s14b")
    assert shown.status == 200 and "pair-system" not in shown.text
    held = len(op.store.events())
    assert b._send("save", {"_phase": A.AFTER_REVEAL}).status == 422  # NOT_REVEALED
    assert len(op.store.events()) == held
    hosted(op, "REMOTE-2", "s14b", A.INDEPENDENT)
    assert states(op, "REMOTE-2")["s14a"] == states(op, "REMOTE-2")["s14b"] == \
        F.AFTER_REVEAL_DUE
    assert states(op, "REMOTE-1")["s14b"] == F.AFTER_REVEAL_DUE  # the post was revealed
    with pytest.raises(A.AdjudicationError, match="^SYSTEM_READING_ALREADY_SEEN$"):
        hosted(op, "REMOTE-1", "s14b", A.INDEPENDENT)
    with pytest.raises(A.AdjudicationError, match="^AFTER_REVEAL_REFERS_TO_OWN_INDEPENDENT$"):
        hosted(op, "REMOTE-1", "s14b", A.AFTER_REVEAL, blind=True, refers=False)


def test_blind_label_contradicting_the_records_is_refused(op):
    """Both directions, through ``append_annotation`` (local) and ``store.append`` (hosted)."""
    base = op.base
    paste(base, op.info["listed"])
    reviewers = A.load_reviewers(base / "reviewers.toml")
    e = reviewers.entries[TWO]
    who = A.Session(e.login, e.name, e.role, e.access, False, reviewers.scope)
    bundle = A.load_bundle(base / "bundle", A.FULL)

    def local(item_id, phase, *, blind, refers_to=None):
        reading, verdicts, form = SEED._reading(bundle, item_id, after=phase == A.AFTER_REVEAL)
        records = A.read_annotations(base).records
        _d, checks, _c = A.check_reading(bundle, bundle.items[item_id], A.clean_reading(
            reading, bundle.items[item_id], bundle), revealed=phase == A.AFTER_REVEAL,
            records=records, login=who.login, flags=form["flags"],
            confidence=form["confidence"], notes=form["notes"])
        return A.append_annotation(base, bundle, who, item_id=item_id, phase=phase, blind=blind,
                                   reading=reading, field_verdicts=verdicts, flags=form["flags"],
                                   confidence=form["confidence"], notes=form["notes"],
                                   refers_to=refers_to, acknowledged_warnings=checks.warnings)

    ind = local("s06a", A.INDEPENDENT, blind=True)
    A.mark_system_shown(base, bundle, who, "s06a")
    with pytest.raises(A.AdjudicationError,
                       match="^NOT_BLIND_BUT_AN_INDEPENDENT_READING_EXISTS$"):
        local("s06a", A.AFTER_REVEAL, blind=False)  # an independent reading exists: blind
    with pytest.raises(A.AdjudicationError, match="^AFTER_REVEAL_REFERS_TO_OWN_INDEPENDENT$"):
        local("s06a", A.AFTER_REVEAL, blind=False, refers_to=ind["seq"])
    with pytest.raises(A.AdjudicationError, match="^AFTER_REVEAL_REFERS_TO_OWN_INDEPENDENT$"):
        local("s06a", A.AFTER_REVEAL, blind=True)  # blind, but naming no independent reading
    assert local("s06a", A.AFTER_REVEAL, blind=True, refers_to=ind["seq"])["blind"] is True


def test_blind_label_contradicting_the_records_is_refused_by_the_store(op):
    cutover(op)
    raise_(op)
    hosted(op, "REMOTE-1", "s24a", A.INDEPENDENT)
    reveal(op, "REMOTE-1", "s24a")
    with pytest.raises(A.AdjudicationError,
                       match="^NOT_BLIND_BUT_AN_INDEPENDENT_READING_EXISTS$"):
        hosted(op, "REMOTE-1", "s24a", A.AFTER_REVEAL, blind=False)
    with pytest.raises(A.AdjudicationError, match="^AFTER_REVEAL_REFERS_TO_OWN_INDEPENDENT$"):
        hosted(op, "REMOTE-1", "s24a", A.AFTER_REVEAL, blind=True, refers=False)
    assert hosted(op, "REMOTE-1", "s24a", A.AFTER_REVEAL)["blind"] is True


def test_a_listed_form_cannot_be_revealed_before_its_independent_reading(op):
    from reviewer_web import forms as F

    cutover(op)
    raise_(op)
    one = states(op, "REMOTE-1")
    assert [one[i] for i in ("s06a", "s22a", "s22b", "s24a")] == [F.INDEPENDENT_DUE] * 4
    for item_id in ("s06a", "s24a"):  # alone on their post among the offered forms
        with pytest.raises(A.AdjudicationError, match="^AFTER_REVEAL_REFERS_TO_OWN_INDEPENDENT$"):
            hosted(op, "REMOTE-1", item_id, A.AFTER_REVEAL, blind=True, refers=False)
        hosted(op, "REMOTE-1", item_id, A.INDEPENDENT)
        assert states(op, "REMOTE-1")[item_id] == F.AFTER_REVEAL_DUE
    hosted(op, "REMOTE-1", "s22a", A.INDEPENDENT)
    assert states(op, "REMOTE-1")["s22a"] == F.REVEAL_PENDING  # s22b, another listed sequence
    with pytest.raises(A.AdjudicationError, match="^BLIND_FIRST_PER_POST$"):
        hosted(op, "REMOTE-1", "s22a", A.AFTER_REVEAL)
    hosted(op, "REMOTE-1", "s22b", A.INDEPENDENT)
    assert states(op, "REMOTE-1")["s22a"] == F.AFTER_REVEAL_DUE


# ------------------------------------------------------------------ the site


class _Site:
    """The web app over the operator's store, as ``hosted_web_site.Site`` offers it to a
    ``Browser`` (sign-in through the outbox)."""

    def __init__(self, op):
        from hosted_web_site import SECRET, Clock
        from reviewer_web import app as web
        from reviewer_web import mail
        from reviewer_web.store import Store

        self.admin, self.dsn = op.store, op.dsn
        self.outbox, self.clock = mail.Outbox(), Clock()
        self.app = web.create_app(Store(op.dsn), self.outbox, {
            "SESSION_SECRET": SECRET, "SITE_ENV": "test", "CLOCK": self.clock,
            "SIGN_IN_FLOOR_SECONDS": 0})
        self.bundle = op.store.active_bundle()

    @property
    def reviewers(self) -> dict:
        return {r.alias: r for r in self.admin.reviewers()}

    def code(self) -> str:
        return re.search(r"\b(\d{6})\b", self.outbox.sent[-1][2]).group(1)

    def sql(self, statement: str, *values) -> list:
        with self.admin.connection() as conn:
            cur = conn.execute(statement, values)
            return cur.fetchall() if cur.description else []


def test_site_routes_under_a_listed_scope(op):
    from hosted_web_site import Browser, scenario_reading

    cutover(op)
    paste(op.base, op.info["listed"])
    op.run("publish-bundle", "--demo", op.base)
    site = _Site(op)
    b = Browser(site).sign_in("REMOTE-1")
    bundle_id = site.bundle.bundle_id
    # Between the publication and the rows: the listed forms and their charts are not served.
    assert b.get("/form/s06a").status_code == 404
    assert b.get(f"/media/{bundle_id}/s06/{FOLDER.CHART}").status_code == 404
    op.run("sync-reviewers", "--demo")
    site.bundle = op.store.active_bundle()
    dashboard = b.get("/").get_data(as_text=True)
    assert all(f"Sequence {n}" in dashboard for n in range(1, 12))
    blind = b.open("s06a")
    assert blind.status == 200 and "pair-system" not in blind.text  # nothing of the system
    assert b.get(f"/media/{bundle_id}/s06/{FOLDER.CHART}").status_code == 200
    sampled = [i for i, x in A.load_bundle(op.base / "bundle", A.FULL).items.items()
               if x["sequence_id"] is None]
    assert sampled  # the folder's sampled label-only posts
    for path in ("/form/s04a", "/form/s24b", "/form/s29a", f"/form/{sampled[0]}",
                 f"/media/{bundle_id}/p01/chart-p01.png"):
        assert b.get(path).status_code == 404, path
    # s14b: its post was revealed in the prefix: the form after the reveal, saved not blind.
    shown = b.open("s14b")
    assert shown.status == 200 and "pair-system" in shown.text
    reading, form = scenario_reading(site.bundle, "s14b")
    b.fill(reading)
    b.set({n: "YES" for n in R.MAPPING_FIELDS if n in b.shown.names})
    saved = b.save(confidence=form["confidence"], flags=form["flags"], notes=form["notes"])
    assert "Saved." in saved.text, saved.visible()[:400]
    last = [e for e in op.store.events() if e["item_id"] == "s14b"][-1]
    assert (last["phase"], json.loads(bytes(last["line"]))["blind"]) == (A.AFTER_REVEAL, False)


# ------------------------------------------------------------------ home, lowering, rows


def test_import_log_brings_listed_hosted_readings_home(op):
    """The hosted saves on listed forms come home (``pull-to-local``); parity and verify PASS;
    the approver's RETURN of a listed form's reading is pushed to the site."""
    cutover(op)
    raise_(op)
    hosted(op, "REMOTE-1", "s06a", A.INDEPENDENT)
    reveal(op, "REMOTE-1", "s06a")
    after = hosted(op, "REMOTE-1", "s06a", A.AFTER_REVEAL)
    op.run("pull-to-local")
    local = A.read_annotations(op.base).records
    assert [r["phase"] for r in local if r["item_id"] == "s06a"] == [
        A.INDEPENDENT, A.SYSTEM_SHOWN, A.AFTER_REVEAL]
    assert op.run("parity").splitlines()[-1].endswith(": PASS, 3 reviewer(s)")
    assert "verify: PASS" in op.run("verify")
    reviewers = A.load_reviewers(op.base / "reviewers.toml")
    e = reviewers.entries["approver.local"]
    approver = A.Session(e.login, e.name, e.role, e.access, False, reviewers.scope)
    bundle = A.load_bundle(op.base / "bundle", A.FULL)
    home = next(r for r in local if r["item_id"] == "s06a" and r["phase"] == A.AFTER_REVEAL)
    A.append_annotation(op.base, bundle, approver, item_id="s06a", phase=A.APPROVAL, blind=False,
                        reading={}, refers_to=home["seq"], outcome="RETURN",
                        notes="invented return")
    op.run("push-returns")
    returned = [e for e in op.store.events() if e["origin"] == "RETURN" and e["item_id"] == "s06a"]
    assert len(returned) == 1 and json.loads(bytes(returned[0]["line"]))["refers_to"] == \
        after["seq"]
    from reviewer_web import forms as F
    assert states(op, "REMOTE-1")["s06a"] == F.RETURNED
    assert op.run("parity").splitlines()[-1].endswith(": PASS, 3 reviewer(s)")
    assert "verify: PASS" in op.run("verify")


def test_lowering_after_saves_keeps_parity_and_prefix_states(op):
    """Saves on listed forms, brought home; the lowering (rows first, then the publication):
    parity, verify and the prefix's states as before; a re-raise gives the saves back."""
    from reviewer_web import forms as F

    cutover(op)
    prefix_before = {a: {i: states(op, a)[i] for i in PREFIX_FORMS}
                     for a in ("REMOTE-1", "OWNER-REVIEWER")}
    raise_(op)
    reveal(op, "REMOTE-1", "s14b")
    hosted(op, "REMOTE-1", "s14b", A.AFTER_REVEAL, blind=False)
    hosted(op, "REMOTE-1", "s22a", A.INDEPENDENT)
    hosted(op, "REMOTE-1", "s22b", A.INDEPENDENT)
    op.run("pull-to-local")
    listed_states = states(op, "REMOTE-1")
    unpaste(op.base)
    op.run("sync-reviewers", "--demo")
    op.run("publish-bundle", "--demo", op.base)
    assert op.run("parity").splitlines()[-1].endswith(": PASS, 3 reviewer(s)")
    assert "verify: PASS" in op.run("verify")
    for alias, held in prefix_before.items():
        assert {i: states(op, alias)[i] for i in PREFIX_FORMS} == held
    assert "s22a" not in states(op, "REMOTE-1")
    raise_(op)  # the re-raise
    assert states(op, "REMOTE-1") == listed_states
    assert states(op, "REMOTE-1")["s14b"] == F.DONE
    assert op.run("parity").splitlines()[-1].endswith(": PASS, 3 reviewer(s)")
    assert "verify: PASS" in op.run("verify")


def test_old_schema_from_git_with_events_takes_cli_init_db(op):
    """Production's shape (the schema without the two list columns, as at ad53ad9) holding a
    real-kind database's rows: reviewers, a publication with its chart, events, a web session.
    ``init-db`` (not --preview) adds the columns, empty; nothing else moves; the trigger still
    refuses an UPDATE of an event."""
    import psycopg

    cutover(op)
    with op.store.connection() as conn:
        conn.execute("DELETE FROM database_kind")  # production: no preview marker
        conn.execute("INSERT INTO web_session (token_sha256, reviewer_id, created_at,"
                     " last_seen_at, expires_at) SELECT repeat('a', 64), id, now(), now(),"
                     " now() + interval '1 day' FROM reviewer WHERE alias = 'REMOTE-1'")
    with psycopg.connect(op.dsn, autocommit=True) as conn:
        conn.execute("ALTER TABLE bundle DROP COLUMN listed_sequences")
        conn.execute("ALTER TABLE reviewer DROP COLUMN listed_sequences")

    def shape(address: str) -> list:
        with psycopg.connect(address) as conn:
            return conn.execute("SELECT table_name, column_name, data_type, is_nullable,"
                                " column_default FROM information_schema.columns WHERE"
                                " table_schema = current_schema() ORDER BY 1, 2").fetchall()

    try:
        old = subprocess.run(["git", "-C", str(REPO), "show",
                              "ad53ad9:hosted/reviewer_web/schema.sql"],
                             capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        history_missing("the commit ad53ad9")
    production = fresh_database()
    with psycopg.connect(production, autocommit=True) as conn:
        conn.execute(old)
    assert shape(op.dsn) == shape(production)  # exactly production's columns

    def rows() -> dict:
        with psycopg.connect(op.dsn) as conn:
            return {t: conn.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall()
                    for t in ("event", "media", "web_session", "chain_anchor")}

    held, events = rows(), op.store.events()
    assert held["event"] and held["media"] and held["web_session"]
    out = op.run("init-db")
    assert "marked as a PREVIEW" not in out and not op.store.is_preview()
    assert rows() == held and op.store.events() == events
    assert {r.alias: r.listed_sequences for r in op.store.reviewers()} == {
        r.alias: () for r in op.store.reviewers()}
    assert op.store.published(demo=True)["listed_sequences"] == ()
    with psycopg.connect(op.dsn, autocommit=True) as conn, \
            pytest.raises(psycopg.Error, match="APPEND_ONLY"):
        conn.execute("UPDATE event SET phase = phase")
    assert "verify: PASS" in op.run("verify")


def test_every_upsert_caller_keeps_the_list(op):
    """After the raise, every command that writes a reviewer row keeps its list: revoke,
    restore-access, invite, unlock, a test identity, sync-reviewers again."""
    cutover(op)
    raise_(op)

    def lists() -> dict:
        return {r.alias: r.listed_sequences for r in op.store.reviewers()}

    held = lists()
    assert held["REMOTE-1"] == tuple(op.info["listed"])
    for argv in (("revoke", "REMOTE-2"), ("restore-access", "REMOTE-2"),
                 ("invite", "REMOTE-1", "--kind", "continue"), ("unlock", "REMOTE-1"),
                 ("sync-reviewers", "--demo")):
        op.run(*argv)
        assert lists() == held, argv
    op.run("sync-reviewers", "--test-identity", "TEST-1")  # the demonstration publication's
    assert lists()["TEST-1"] == tuple(op.info["listed"])


def test_a_new_row_created_while_listed_gets_the_list(op):
    cutover(op)
    raise_(op)
    path = op.base / "reviewers.toml"
    path.write_text(path.read_text() + '\n[[reviewer]]\nlogin = "third@example.invalid"\n'
                    'name = "Third Example"\nrole = "REVIEWER"\naccess = "FULL"\n')
    out = op.run("sync-reviewers", "--demo")
    [new] = [r for r in op.store.reviewers() if r.login == "third@example.invalid"]
    assert new.listed_sequences == tuple(op.info["listed"]) and new.scope == A.scope_of(
        5, op.info["listed"])
    assert f"{new.alias}: id {new.id}" in out
