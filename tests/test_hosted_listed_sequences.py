"""The explicit list of sequences: the reviewers file's ``additional_sequences`` offers the first N
sequences AND the listed ones; exactly their material is published and assigned, nothing else.

INVENTED data only: ``scripts/hosted_listed_rehearsal_folder.py`` (the demo bundle rearranged: a
prefix of 5 sequences finished by two reviewers, CHECK and DESIGN alternating beyond it, two-form
posts split across sequences) through the core, the operator tool and the store on a real
(embedded) Postgres, and the site's own page functions on what the store serves. No network.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import os
import re
import subprocess
from pathlib import Path

import pytest
from hosted_pg import REPO, dsn  # noqa: F401 - fixtures
from test_adjudication import StreamlitHeaders
from test_hosted_admin import FORBIDDEN, cli  # noqa: F401 - fixtures

from tradingbot.runtime import adjudication as A


def _script(name: str):
    spec = importlib.util.spec_from_file_location(f"{name}_listed_tests",
                                                  REPO / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


FOLDER = _script("hosted_listed_rehearsal_folder")
SEED = _script("hosted_acceptance_seed")
PREFIX = ["scs01", "scs02", "scs03", "scs05", "scs14"]
PREFIX_FORMS = ["s01a", "s02a", "s03a", "s05a", "s14a"]
LISTED = ["scs06", "scs14x", "scs22", "scs22x", "scs24", "scs29x"]  # CHECK beyond the prefix
LISTED_FORMS = ["s06a", "s14b", "s22a", "s22b", "s24a", "s29b"]
ONE, OWNER_LOGIN = "reviewer@example.invalid", "Owner.Reviewer"


@pytest.fixture
def folder(tmp_path) -> tuple[Path, dict]:
    base = tmp_path / "adjudication"
    return base, FOLDER.write(base)


def paste(base: Path, listed, *, at_top: bool = True) -> None:
    """The owner's edit: the line at the top of his reviewers file (or, wrongly, at the end)."""
    path = base / "reviewers.toml"
    line = "additional_sequences = [" + ", ".join(f'"{s}"' for s in listed) + "]\n"
    text = path.read_text()
    path.write_text(line + text if at_top else text + line)


def session(base: Path, login: str, scope=None) -> A.Session:
    reviewers = A.load_reviewers(base / "reviewers.toml")
    e = reviewers.entries[login.casefold()]
    return A.Session(e.login, e.name, e.role, e.access, False,
                     reviewers.scope if scope is None else scope)


# ------------------------------------------------------------------ the folder itself


def test_the_rehearsal_folder_is_what_its_text_says(folder):
    base, info = folder
    assert info["listed"] == LISTED
    b = A.load_bundle(base / "bundle", A.FULL)
    assert [s["sequence_id"] for s in b.sequences[:5]] == PREFIX
    assert [i["item_id"] for _s, items in A.ordered(b, 5) for i in items] == PREFIX_FORMS
    assert {s["sequence_id"]: s["set"] for s in b.sequences if s["sequence_id"] in LISTED} == {
        s: "CHECK" for s in LISTED}
    assert [s["sequence_id"] for s in b.sequences[5:] if s["set"] == "CHECK"] == LISTED
    assert (base / FOLDER.LIST_FILE).read_text() == (
        "additional_sequences = [\n" + "".join(f'    "{s}",\n' for s in LISTED) + "]\n")
    assert os.stat(base / FOLDER.LIST_FILE).st_mode & 0o777 == 0o600
    # Both reviewers finished the prefix; one differing form is decided, the other is not.
    records = A.read_annotations(base).records
    for login in (ONE, OWNER_LOGIN):
        p = A.progress(b, [r for r in records if r["annotator"]["login"] == login],
                       session(base, login))
        assert (p.done, p.total) == (5, 5)
    assert A.effective_approval(records, info["differing"][0], b) is not None
    assert A.effective_approval(records, info["undecided"][0], b) is None


# ------------------------------------------------------------------ the reviewers file


def test_the_key_is_read_and_an_old_file_is_unchanged(folder):
    base, _info = folder
    old = A.load_reviewers(base / "reviewers.toml")
    assert (old.additional_sequences, old.scope) == ((), 5)  # the plain integer, as before
    loop = [("Host", "127.0.0.1:8620"), ("Origin", "http://127.0.0.1:8620")]
    local = {A.LOCAL_IDENTITY_ENV: ONE}
    assert A.resolve_session(StreamlitHeaders(loop), local, old, 8620).scope == 5
    paste(base, LISTED)
    new = A.load_reviewers(base / "reviewers.toml")
    assert new.additional_sequences == tuple(LISTED)
    assert new.scope == A.Scope(5, tuple(LISTED)) and str(new.scope) == "5 and 6 listed"
    assert A.resolve_session(StreamlitHeaders(loop), local, new, 8620).scope == new.scope
    assert new.entries == old.entries and new.scope_sequences == 5


@pytest.mark.parametrize("value", ['"scs06"', '["scs 06"]', '["scs06", "scs06"]', '[1]',
                                   "[" + ", ".join(f'"x{n}"' for n in range(101)) + "]"])
def test_a_list_of_another_shape_is_refused(folder, value):
    base, _info = folder
    path = base / "reviewers.toml"
    path.write_text(f"additional_sequences = {value}\n" + path.read_text())
    with pytest.raises(A.AdjudicationError, match="^REVIEWERS_FILE_UNREADABLE$"):
        A.load_reviewers(path)


def test_the_key_below_a_reviewer_is_refused_never_ignored(folder):
    base, _info = folder
    paste(base, LISTED, at_top=False)
    with pytest.raises(A.AdjudicationError, match="^REVIEWERS_FILE_ENTRY$"):
        A.load_reviewers(base / "reviewers.toml")


def test_an_empty_list_is_no_list(folder):
    base, _info = folder
    paste(base, [])
    assert A.load_reviewers(base / "reviewers.toml").scope == 5


# ------------------------------------------------------------------ the core


def test_ordered_offers_the_prefix_then_exactly_the_listed_in_review_order(folder):
    base, _info = folder
    b = A.load_bundle(base / "bundle", A.FULL)
    scope = A.scope_of(5, LISTED)
    got = A.ordered(b, scope)
    assert [s for s, _ in got] == PREFIX + LISTED
    assert [i["item_id"] for _s, items in got for i in items] == PREFIX_FORMS + LISTED_FORMS
    assert A.ordered(b, A.scope_of(5, LISTED[::-1])) == got  # the file's order does not matter
    # An id inside the prefix is offered once, where the prefix offers it.
    assert A.ordered(b, A.scope_of(5, ["scs02", *LISTED])) == got
    # The plain integer: exactly the slice of before.
    assert A.ordered(b, 5) == [(s["sequence_id"], items) for s, (_x, items) in
                               zip(b.sequences[:5], A.ordered(b)[:5], strict=True)]
    with pytest.raises(A.AdjudicationError, match="^LISTED_SEQUENCE_UNKNOWN$"):
        A.ordered(b, A.scope_of(5, ["scs06", "no_such_sequence"]))
    # A DESIGN id is refused, wherever the bundle carries its sets (inside the prefix too).
    for design in ("scs04", "scs03"):
        with pytest.raises(A.AdjudicationError, match="^LISTED_SEQUENCE_IS_DESIGN$"):
            A.ordered(b, A.scope_of(5, [*LISTED, design]))
    assert A.listed_by_set(b, A.scope_of(5, [*LISTED, "scs04", "scs02", "nope"])) == (7, 1, 0, 1)
    # The items of no sequence only once every sequence is offered (a publication carries no
    # set: there every id may be listed).
    assert None not in [s for s, _ in got]
    bare = dataclasses.replace(b, carries_sets=False, root=None,
                               sequences=[{**s, "set": None} for s in b.sequences])
    every = [s["sequence_id"] for s in b.sequences[5:]]
    assert A.ordered(bare, A.scope_of(5, every)) == A.ordered(bare)
    assert A.ordered(bare, A.scope_of(5, every))[-1][0] is None


def test_blind_first_and_the_scope_hold_across_the_list(folder):
    base, _info = folder
    b = A.load_bundle(base / "bundle", A.FULL)
    paste(base, LISTED)
    one = session(base, ONE)
    prefix_only = dataclasses.replace(one, scope=5)

    def independent(who, item_id):
        reading, _verdicts, form = SEED._reading(b, item_id, after=False)
        records = A.read_annotations(base).records
        _d, checks, _c = A.check_reading(b, b.items[item_id], A.clean_reading(
            reading, b.items[item_id], b), revealed=False, records=records, login=who.login,
            flags=form["flags"], confidence=form["confidence"], notes=form["notes"])
        return A.append_annotation(base, b, who, item_id=item_id, phase=A.INDEPENDENT,
                                   blind=True, reading=reading, flags=form["flags"],
                                   confidence=form["confidence"], notes=form["notes"],
                                   acknowledged_warnings=checks.warnings)

    def after(who, item_id, *, blind=True):
        reading, verdicts, form = SEED._reading(b, item_id, after=True)
        records = A.read_annotations(base).records
        ind = A.latest_own_reading([r for r in records if r["phase"] == A.INDEPENDENT],
                                   item_id, b, who.login)
        _d, checks, _c = A.check_reading(b, b.items[item_id], A.clean_reading(
            reading, b.items[item_id], b), revealed=True, records=records, login=who.login,
            flags=form["flags"], confidence=form["confidence"], notes=form["notes"])
        return A.append_annotation(base, b, who, item_id=item_id, phase=A.AFTER_REVEAL,
                                   blind=blind, reading=reading, field_verdicts=verdicts,
                                   flags=form["flags"], confidence=form["confidence"],
                                   notes=form["notes"],
                                   refers_to=ind["seq"] if blind and ind else None,
                                   acknowledged_warnings=checks.warnings)

    # Outside the scope: a listed form for a prefix-only session; an unlisted one for anybody.
    for who, item_id in ((prefix_only, "s06a"), (one, "s04a"), (one, "s24b")):
        with pytest.raises(A.AdjudicationError, match="^OUTSIDE_SCOPE$"):
            independent(who, item_id)
    # The G8 form: its post's prefix form was revealed, so no independent reading any more...
    with pytest.raises(A.AdjudicationError, match="^SYSTEM_READING_ALREADY_SEEN$"):
        independent(one, "s14b")
    # ... and its reading after the reveal is stored as not blind.
    A.mark_system_shown(base, b, one, "s14b")
    assert after(one, "s14b", blind=False)["blind"] is False
    # A post shared by two listed sequences: the reveal waits for both independent readings.
    independent(one, "s22a")
    with pytest.raises(A.AdjudicationError, match="^BLIND_FIRST_PER_POST$"):
        after(one, "s22a")
    assert set(A.post_siblings(b, b.items["s22a"], one.scope)) == {"s22a", "s22b"}
    assert A.post_siblings(b, b.items["s24a"], one.scope) == ["s24a"]  # s24b is not offered
    independent(one, "s22b")
    A.mark_system_shown(base, b, one, "s22a")
    assert after(one, "s22a")["blind"] is True
    p = A.progress(b, A.read_annotations(base).records, one)
    assert (p.total, p.sequences, p.done) == (11, 11, 5 + 2)  # the prefix, s14b, s22a


# ------------------------------------------------------------------ the operator tool and the site


def _material(b: A.Bundle, scope) -> tuple[set, set, set]:
    shown = [i for _s, items in A.ordered(b, scope) for i in items]
    own = {i["post_ref"] for i in shown}
    return own, {r for i in shown for r in i["context_refs"]} - own, {
        n for r in own for n in b.posts[r]["media"]}


def _site_view(store, alias: str):
    from reviewer_web import forms as F
    from reviewer_web import progress as P

    row = next(r for r in store.reviewers() if r.alias == alias)
    bundle, records = store.bundle_for(row), store.records_of(row)
    s = row.session()
    return row, bundle, records, F.states(bundle, s, records), P.dashboard(bundle, s, records)


def test_the_raise_from_a_prefix_to_the_prefix_and_the_list_end_to_end(
        cli, dsn, folder, tmp_path, monkeypatch, capsys):  # noqa: F811
    from reviewer_web import forms as F
    from reviewer_web.store import AdminStore

    base, info = folder
    keys = tmp_path / "keys"
    keys.mkdir(mode=0o700)
    (keys / "owner-address").write_text("owner.rehearsal@example.invalid\n")
    os.chmod(keys / "owner-address", 0o600)
    monkeypatch.setenv(cli.URL_ENV, dsn)
    monkeypatch.delenv(cli.UNPOOLED_ENV, raising=False)
    monkeypatch.setenv(A.DIR_ENV, str(base))
    monkeypatch.setenv(cli.OWNER_ADDRESS_ENV, str(keys / "owner-address"))
    store = AdminStore(dsn)

    def run(*argv, code=0) -> str:
        capsys.readouterr()
        got = cli.main([str(a) for a in argv])
        printed = "".join(capsys.readouterr())
        assert not [w for w in (*FORBIDDEN, "Owner.Reviewer", "Approver.Local") if w in printed
                    ], printed
        assert got == code, printed
        return printed

    # The cutover at the prefix, as rehearsed before (R2 to R4 of the findings).
    run("init-db", "--preview")
    out = run("publish-bundle", "--demo", base)
    assert re.search(r": scope 5 of \d+ sequence\(s\);", out) and "listed" not in out
    out = run("sync-reviewers", "--demo")
    assert [ln.split(": id ")[0] for ln in out.splitlines() if ": id " in ln] == [
        "REMOTE-1", "REMOTE-2", "OWNER-REVIEWER"] and "scope 5, bundle" in out
    run("sync-reviewers", "--test-identity", "TEST-1")
    run("import-log", "--cutover")
    run("push-returns")
    out = run("parity")
    assert out.splitlines()[-1].endswith(": PASS, 3 reviewer(s)")
    for line in info["before"].values():
        assert line in out.splitlines(), (line, out)
    assert "verify: PASS" in run("verify")
    # What must not move (R4): every line, the site's state and place of each prefix form,
    # the approvals, the local log.
    events = store.events()
    log_bytes = A.annotations_path(base).read_bytes()
    before = {a: _site_view(store, a) for a in ("REMOTE-1", "OWNER-REVIEWER")}

    # The cut for "the prefix plus this list", BEFORE the owner's file holds it.
    full = A.load_bundle(base / "bundle", A.FULL)
    scope = A.scope_of(5, LISTED)
    own0, ctx0, img0 = _material(full, 5)
    own1, ctx1, img1 = _material(full, scope)
    listed_file = base / FOLDER.LIST_FILE
    out = run("publish-bundle", "--demo", base, "--check-only", "--listed", listed_file)
    first_alone, with_list = (re.search(rf"^cut digest {what}: ([0-9a-f]{{64}})$", out,
                                        re.MULTILINE).group(1)
                              for what in ("of the first 5 alone", "with the list"))
    # What the store holds today IS the first 5 alone: matched read-only, before any publish.
    assert re.search(rf"^demonstration bundle \w+: published .*, stored digest {first_alone}$",
                     run("status"), re.MULTILINE)
    assert re.search(r": scope 5 and 6 listed of \d+ sequence\(s\);", out)
    assert ("offered: the first 5 sequence(s), 5 form(s); listed 6 sequence(s) beyond them, 6 "
            "form(s); listed ids inside the first 5, offered once: 0") in out
    assert ("listed forms on a post with a form of the first 5 (no blind step once that form was "
            "revealed): 1") in out  # s14b
    # The three columns (the first 5 alone | with the list | new), read off the two cuts.
    assert "  stubs (an unlisted form's place among its post's forms; no reading) | 1 | 2 | 2\n" \
        in out  # s14b alone; s24b and s29a with the list
    assert "    of them carrying a market code | 0 | 1 | 1\n" in out  # s29a, before s29b
    assert "the store's pre-database checks (AdminStore.publish_bundle's, no database): PASS" \
        in out and re.search(r"^cut digest with the list: [0-9a-f]{64}$", out, re.MULTILINE)
    chart = (base / "bundle" / "media" / FOLDER.CHART).read_bytes()
    assert (f"  posts published whole (text, numbers, links, charts) | {len(own0)} | {len(own1)} | "
            f"{len(own1 - own0)}\n") in out
    assert (f"  earlier posts (time and text), all | {len(ctx0)} | {len(ctx1)} | "
            f"{len(ctx1 - ctx0 - own0)}\n") in out
    assert "  charts | 1 | 2 | 1\n" in out  # the prefix's chart, and the listed post's
    first_chart = (base / "bundle" / "media" / FOLDER.PREFIX_CHART).stat().st_size
    assert (f"  chart bytes | {first_chart} | {first_chart + len(chart)} | {len(chart)}\n") in out
    assert img0 == {FOLDER.PREFIX_CHART} and img1 - img0 == {FOLDER.CHART}
    assert "chart-p01.png" not in img1  # an unlisted post's chart
    assert "parity with the full bundle: PASS" in out and "nothing uploaded" in out
    assert store.published(demo=True)["listed_sequences"] == ()
    assert run("publish-bundle", "--demo", base, "--listed", listed_file, code=2) == \
        "refused: LISTED_FILE_ONLY_WITH_CHECK_ONLY\n"
    os.chmod(listed_file, 0o644)
    assert "refused: " in run("publish-bundle", "--demo", base, "--check-only", "--listed",
                              listed_file, code=2)
    os.chmod(listed_file, 0o600)
    bad = tmp_path / "bad.toml"
    bad.write_text('additional_sequences = ["scs06"]\nscope_sequences = 9\n')
    os.chmod(bad, 0o600)
    assert run("publish-bundle", "--demo", base, "--check-only", "--listed", bad, code=2) == \
        "refused: LISTED_FILE_UNREADABLE\n"

    # The owner's paste; the reviewers first is refused and changes nothing.
    paste(base, LISTED)
    early = run("sync-reviewers", "--demo", code=2)  # the list's lines, then the refusal
    assert early.startswith("listed sequences by set: CHECK 6 | DESIGN 0 | no set 0 | inside the "
                            "first 5 0\n") and early.endswith("\nrefused: SCOPE_NOT_PUBLISHED\n")
    assert {r.alias: (r.scope_sequences, r.listed_sequences) for r in store.reviewers()
            if not r.is_test} == {a: (5, ()) for a in ("REMOTE-1", "REMOTE-2", "OWNER-REVIEWER")}
    checked = run("publish-bundle", "--demo", base, "--check-only")
    assert re.sub(r"\(the list is the --listed file's, not the reviewers file's\)", "", out) \
        .replace(" \n", "\n") == checked  # the same cut from the file as from --listed
    assert run("publish-bundle", "--demo", base, "--check-only", "--listed", listed_file,
               code=2) == "refused: REVIEWERS_FILE_ALREADY_LISTS_SEQUENCES\n"
    refusal = run("publish-bundle", "--demo", base, "--expect-digest", "0" * 64, code=2)
    assert refusal.endswith("NOT the expected one\nrefused: CUT_DIGEST_DIFFERS\n")
    assert store.published(demo=True)["listed_sequences"] == ()  # nothing was uploaded
    published_out = run("publish-bundle", "--demo", base, "--expect-digest", with_list)
    assert f"cut digest: {with_list}: as expected" in published_out
    assert "published and active" in published_out
    assert re.search(rf"^demonstration bundle \w+: published .*, stored digest {with_list}$",
                     run("status"), re.MULTILINE)  # the store holds exactly the counted cut
    held = run("verify")
    assert (f"published digests: of what the store holds {with_list} | of the fresh cut "
            f"{with_list}\n") in held and "verify: PASS" in held
    published = store.published(demo=True)
    assert (published["scope_sequences"], published["listed_sequences"]) == (5, tuple(LISTED))

    # EXACTLY the listed sequences' material was added, computed here from the bundle.
    part = store.active_bundle()
    stubs = {"s24b", "s29a"}  # the unlisted forms of listed forms' posts: their places
    assert set(part.items) == set(PREFIX_FORMS + LISTED_FORMS) | stubs
    with store.connection() as conn:
        files = list(map(bytes, conn.execute(
            "SELECT manifest, sequences, items, posts FROM bundle WHERE bundle_id = %s",
            (full.bundle_id,)).fetchone()))
        names = {n for (n,) in conn.execute("SELECT name FROM media WHERE bundle_id = %s",
                                            (full.bundle_id,)).fetchall()}
    _full, cut, media = cli.subset(base, scope)
    assert files == cut and names == set(media) == img1 == {FOLDER.CHART, FOLDER.PREFIX_CHART}
    [stub] = [json.loads(x) for x in files[2].decode().splitlines()
              if json.loads(x)["item_id"] == "s24b"]
    assert set(stub) == {"item_id", "kind", "post_ref", "slot", "order_in_sequence"}
    [ahead] = [json.loads(x) for x in files[2].decode().splitlines()
               if json.loads(x)["item_id"] == "s29a"]  # before a listed form: and its market
    assert set(ahead) == {"item_id", "kind", "post_ref", "slot", "order_in_sequence", "ai"}
    assert set(ahead["ai"]) == {"family"} and ahead["ai"]["family"]
    texts = {p for p, post in part.posts.items() if post["text"]}
    assert texts == own1 | ctx1
    # Context is not selection: what a listed form shows of an unlisted DESIGN sequence (its own
    # post s04, as an earlier post) and of a sampled post (p09) is sent; the quoted s07 by id.
    assert {"s04", "p09"} <= texts and "s07" in part.posts and "s07" not in texts
    outside = {i["post_ref"] for i in full.items.values()} - own1 - ctx1
    assert not outside & texts  # no other post's text
    assert b"CHECK" not in b"".join(files) and b"DESIGN" not in b"".join(files)
    seqs = {s["sequence_id"]: s["post_refs"] for s in part.sequences}
    assert all(seqs[s] for s in PREFIX + LISTED) and not any(
        refs for s, refs in seqs.items() if s not in PREFIX + LISTED)

    # The reviewers' rows; then status, parity and verify.
    out = run("sync-reviewers", "--demo")
    assert out.count("scope 5 and 6 listed, bundle") == 3
    status = run("status")
    assert re.search(r"bundle \w+: published [^,]+, scope 5 and 6 listed of \d+ sequence\(s\),",
                     status)  # the publication
    for alias in ("REMOTE-1", "REMOTE-2", "OWNER-REVIEWER"):  # and each row
        assert re.search(rf"^{alias}: bundle \w+, scope 5 and 6 listed, invited", status, re.MULTILINE)
    out = run("parity")
    assert out.splitlines()[-1].endswith(": PASS, 3 reviewer(s)")
    for line in info["after"].values():
        assert line in out.splitlines(), (line, out)
    assert "verify: PASS" in run("verify")

    # The site, by its own page functions on what the store serves REMOTE-1.
    row, bundle, records, states, dash = _site_view(store, "REMOTE-1")
    s = row.session()
    assert list(F.scoped(bundle, s)) == PREFIX_FORMS + LISTED_FORMS
    assert not {"s04a", "s24b", "s29a"} & set(F.scoped(bundle, s))  # 404s on the site
    assert [r["title"] for r in dash["sequences"]] == [f"Sequence {n}" for n in range(1, 12)]
    assert [states[i] for i in PREFIX_FORMS] == [F.DONE] * 5
    assert states["s14b"] == F.AFTER_REVEAL_DUE  # no blind step: its post was revealed
    assert [states[i] for i in ("s06a", "s22a", "s22b", "s24a", "s29b")] == [F.INDEPENDENT_DUE] * 5
    assert F.next_step(bundle, s, records) == "s06a"  # "Continue": the first listed form
    assert store.media(row, "s06", FOLDER.CHART) is not None
    assert store.media(row, "p01", "chart-p01.png") is None  # not offered, not published
    # Nothing of the prefix moved (R4).
    assert store.events() == events and A.annotations_path(base).read_bytes() == log_bytes
    for alias, (_r, _b, _recs, old_states, old_dash) in before.items():
        _r2, _b2, _recs2, new_states, new_dash = _site_view(store, alias)
        assert {i: new_states[i] for i in PREFIX_FORMS} == old_states
        assert {i: new_dash["places"][i] for i in PREFIX_FORMS} == old_dash["places"]
    records = A.read_annotations(base).records
    assert A.effective_approval(records, info["differing"][0], full) is not None
    assert A.effective_approval(records, info["undecided"][0], full) is None

    # Hosted saves on the listed forms, as the site makes them.
    def hosted(item_id, phase, *, blind=True):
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
                notes=form["notes"], refers_to=ind["seq"] if blind and ind else None,
                acknowledged_warnings=checks.warnings)

        return store.append(row, make).records[-1]

    with pytest.raises(A.AdjudicationError, match="^SYSTEM_READING_ALREADY_SEEN$"):
        hosted("s14b", A.INDEPENDENT)
    store.append(row, lambda current: A.build_system_shown(current, bundle, s, "s14b"))
    assert hosted("s14b", A.AFTER_REVEAL, blind=False)["blind"] is False
    hosted("s22a", A.INDEPENDENT)
    assert F.step_state(bundle, s, store.records_of(row), "s22a") == F.REVEAL_PENDING
    hosted("s22b", A.INDEPENDENT)
    assert F.step_state(bundle, s, store.records_of(row), "s22a") == F.AFTER_REVEAL_DUE

    # The lowering and the undo: the publication first is refused while a row has the list.
    path = base / "reviewers.toml"
    path.write_text(path.read_text().split("\n", 1)[1])  # the owner removes his line
    assert run("publish-bundle", "--demo", base, code=2).endswith(
        "\nrefused: SCOPE_BELOW_A_REVIEWER\n")  # after the cut and its parity, nothing stored
    assert store.published(demo=True)["listed_sequences"] == tuple(LISTED)
    assert "scope 5, bundle" in run("sync-reviewers", "--demo")
    run("publish-bundle", "--demo", base)
    assert store.published(demo=True)["listed_sequences"] == ()
    row = next(r for r in store.reviewers() if r.alias == "REMOTE-1")
    assert list(F.scoped(store.bundle_for(row), row.session())) == PREFIX_FORMS


def test_an_old_database_takes_the_migration_and_its_rows_mean_what_they_did(dsn):  # noqa: F811
    import psycopg
    from reviewer_web.store import SCHEMA_SQL, AdminStore

    new = SCHEMA_SQL.read_text(encoding="utf-8")
    added = [ln for ln in new.splitlines() if "listed_sequences" in ln and ln.startswith("ALTER")]
    assert len(added) == 2
    old = "\n".join(ln for ln in new.splitlines() if ln not in added)
    try:  # when the history is at hand: the schema without the two lines is production's
        production = "ad53ad9:hosted/reviewer_web/schema.sql"
        shown = subprocess.run(["git", "-C", str(REPO), "show", production],
                               capture_output=True, text=True, check=True).stdout
        assert "listed_sequences" not in shown
    except (OSError, subprocess.CalledProcessError):
        pass
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(old)
        conn.execute("INSERT INTO reviewer (alias, login, login_shown, name, role, access,"
                     " scope_sequences) VALUES ('REMOTE-1', 'r@example.invalid',"
                     " 'r@example.invalid', '', 'REVIEWER', 'FULL', 20)")
        conn.execute("INSERT INTO bundle (bundle_id, manifest, sequences, items, posts,"
                     " source_sequences, scope_sequences, active) VALUES (%s, '', '', '', '',"
                     " 74, 20, TRUE)", ("ab" * 32,))
    store = AdminStore(dsn)
    store.init_schema()  # the migration
    store.init_schema()  # and again: every statement can be run again
    [row] = store.reviewers()
    assert (row.scope_sequences, row.listed_sequences, row.scope) == (20, (), 20)
    assert row.session().scope == 20  # exactly the session of before
    published = store.published(demo=False)
    assert (published["scope_sequences"], published["listed_sequences"], published["scope"]) == (
        20, (), 20)
    [status] = store.status()
    assert status["scope"] == 20


def test_the_stored_digest_is_read_on_the_schema_of_before_the_migration(
        cli, dsn, folder, tmp_path, monkeypatch, capsys):  # noqa: F811
    """``held-digest`` reads what the store holds with the columns production has today: the
    first N alone's digest is matched read-only BEFORE the migration (``status`` cannot be)."""
    import psycopg

    base, _info = folder
    monkeypatch.setenv(cli.URL_ENV, dsn)
    monkeypatch.delenv(cli.UNPOOLED_ENV, raising=False)
    monkeypatch.setenv(A.DIR_ENV, str(base))

    def run(*argv, code=0) -> str:
        capsys.readouterr()
        got = cli.main([str(a) for a in argv])
        printed = "".join(capsys.readouterr())
        assert got == code, printed
        return printed

    run("init-db", "--preview")
    run("publish-bundle", "--demo", base)
    _full, files, media = cli.subset(base, 5)
    first_alone = cli.C.digest(files, media)
    listed = base / FOLDER.LIST_FILE
    checked = run("publish-bundle", "--demo", base, "--check-only", "--listed", listed)
    assert f"cut digest of the first 5 alone: {first_alone}\n" in checked
    with psycopg.connect(dsn, autocommit=True) as conn:  # production's shape: no list columns
        conn.execute("ALTER TABLE bundle DROP COLUMN listed_sequences")
        conn.execute("ALTER TABLE reviewer DROP COLUMN listed_sequences")
    assert run("status", code=2) == "refused: DATABASE_UndefinedColumn\n"
    out = run("held-digest", "--demo", "--expect", first_alone)
    assert re.fullmatch(rf"demonstration bundle \w{{12}}: stored digest {first_alone}\n"
                        r"stored digest: as expected\n", out)
    assert run("held-digest", "--demo", "--expect", "0" * 64, code=2).endswith(
        "NOT the expected one\nrefused: STORED_DIGEST_DIFFERS\n")
    assert run("held-digest", code=1) == "real bundle: none published\n"


def test_the_list_rule_a_design_id_refused_and_the_exact_frozen_list(
        cli, dsn, folder, tmp_path, monkeypatch, capsys):  # noqa: F811
    """The owner's rule (4 December 2026): a DESIGN id in the list is refused by every command
    that takes a list, after the counts by set are printed; ``--expect-list-sha256`` holds the
    exact frozen list (its canonical form: the list file's own bytes), and on the real data it is
    required whenever a list is in play."""
    import hashlib

    base, info = folder
    monkeypatch.setenv(cli.URL_ENV, dsn)
    monkeypatch.delenv(cli.UNPOOLED_ENV, raising=False)
    monkeypatch.setenv(A.DIR_ENV, str(base))
    from reviewer_web.store import AdminStore

    store = AdminStore(dsn)

    def run(*argv, code=0) -> str:
        capsys.readouterr()
        got = cli.main([str(a) for a in argv])
        printed = "".join(capsys.readouterr())
        assert got == code, printed
        return printed

    def lists() -> tuple:
        return (store.published(demo=True)["listed_sequences"],
                {r.alias: r.listed_sequences for r in store.reviewers() if not r.is_test})

    run("init-db", "--preview")
    run("publish-bundle", "--demo", base)
    run("sync-reviewers", "--demo", "--without-owner")
    listed_file = base / FOLDER.LIST_FILE
    good = hashlib.sha256(listed_file.read_bytes()).hexdigest()
    assert A.list_sha256(info["listed"]) == A.list_sha256(LISTED) == good
    assert A.list_sha256(LISTED[::-1]) != good  # the order is part of the frozen list
    by_set = "listed sequences by set: CHECK 6 | DESIGN 0 | no set 0 | inside the first 5 0\n"

    # The check-only from the list file.
    out = run("publish-bundle", "--demo", base, "--check-only", "--listed", listed_file,
              "--expect-list-sha256", good)
    assert out.startswith(by_set) and f"list sha256: {good}: as expected\n" in out
    out = run("publish-bundle", "--demo", base, "--check-only", "--listed", listed_file,
              "--expect-list-sha256", "0" * 64, code=2)
    assert out.endswith("NOT the expected one\nrefused: LIST_DIFFERS\n")
    assert "transfer accounting" not in out  # refused before anything is cut

    # A DESIGN id: its counts, then the refusal, from every command that takes a list.
    design = tmp_path / "design.toml"
    design.write_bytes(A.list_text([*LISTED, "scs04"]))
    os.chmod(design, 0o600)
    out = run("publish-bundle", "--demo", base, "--check-only", "--listed", design, code=2)
    assert out.startswith(by_set.replace("DESIGN 0", "DESIGN 1"))
    assert out.endswith("refused: LISTED_SEQUENCE_IS_DESIGN\n")
    paste(base, [*LISTED, "scs04"])
    for argv in (("publish-bundle", "--demo", base), ("sync-reviewers", "--demo")):
        out = run(*argv, code=2)
        assert out.startswith(by_set.replace("DESIGN 0", "DESIGN 1")), out
        assert out.endswith("refused: LISTED_SEQUENCE_IS_DESIGN\n"), out
    assert lists() == ((), {"REMOTE-1": (), "REMOTE-2": ()})  # nothing written

    # The exact frozen list, pasted: a wrong hash refuses before anything is written.
    path = base / "reviewers.toml"
    path.write_text(path.read_text().split("\n", 1)[1])
    paste(base, LISTED)
    for argv in (("publish-bundle", "--demo", base), ("sync-reviewers", "--demo")):
        out = run(*argv, "--expect-list-sha256", A.list_sha256(LISTED[::-1]), code=2)
        assert out.startswith(by_set) and out.endswith("refused: LIST_DIFFERS\n"), out
    assert lists() == ((), {"REMOTE-1": (), "REMOTE-2": ()})
    assert f"list sha256: {good}: as expected\n" in run("publish-bundle", "--demo", base,
                                                         "--expect-list-sha256", good)
    assert f"list sha256: {good}: as expected\n" in run(
        "sync-reviewers", "--demo", "--without-owner", "--expect-list-sha256", good)
    assert lists() == (tuple(LISTED), {"REMOTE-1": tuple(LISTED), "REMOTE-2": tuple(LISTED)})

    # On the real data the hash is required whenever a list is in play.
    out = run("publish-bundle", code=2)
    assert out.startswith(by_set) and out.endswith("refused: LIST_SHA256_REQUIRED\n")
    assert run("publish-bundle", "--expect-list-sha256", good, code=2).endswith(
        "refused: DEMO_BUNDLE_NEEDS_DEMO_FLAG\n")  # past the list's rule: the folder is invented
    assert run("sync-reviewers", code=2).endswith("refused: LIST_SHA256_REQUIRED\n")
    out = run("publish-bundle", "--check-only", "--listed", listed_file, code=2)
    assert out.endswith("refused: REVIEWERS_FILE_ALREADY_LISTS_SEQUENCES\n")
    # A hash given where there is no list is refused too.
    path.write_text(path.read_text().split("\n", 1)[1])
    assert run("publish-bundle", "--demo", base, "--check-only", "--expect-list-sha256", good,
               code=2).endswith("refused: LIST_DIFFERS\n")


def test_the_cut_digest_covers_every_file_and_image_in_a_fixed_order():
    """The digest's formula, computed here independently, and every change it must see: a byte
    of a file, the files' order, an image's bytes, an image's name, an image fewer."""
    import hashlib

    from reviewer_web import cut as C

    def h(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    files, media = [b"manifest", b"sequences", b"items", b"posts"], {"b.png": b"2", "a.png": b"1"}
    text = "".join(f"{n}\0{h(f)}\n" for n, f in zip(
        ("manifest.json", "sequences.jsonl", "items.jsonl", "posts.jsonl"), files, strict=True))
    text += "".join(f"media/{n}\0{h(media[n])}\n" for n in ("a.png", "b.png"))
    held = C.digest(files, media)
    assert held == h(text.encode("utf-8"))
    assert C.digest_from_hashes([h(f) for f in files], {n: h(d) for n, d in media.items()}) == held
    others = {C.digest([b"Manifest", *files[1:]], media), C.digest(files[::-1], media),
              C.digest(files, {**media, "a.png": b"one"}), C.digest(files, {"c.png": b"1",
                                                                             "b.png": b"2"}),
              C.digest(files, {"a.png": b"1"})}
    assert len(others) == 5 and held not in others
