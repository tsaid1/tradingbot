"""The per-form guard of the owner's local APPROVER page over the forms of LISTED sequences (the
owner's decision of 4 December 2026): the system's reading, every other reviewer's reading and
every indicator built on them stay hidden for each listed form until the owner's OWN reading of
THAT form after the reveal exists. On the invented rehearsal folder
(``scripts/hosted_listed_rehearsal_folder.py``: a prefix of 5 finished by REMOTE-1 and the owner's
reviewer identity, six listed sequences, two of whose forms share the post s22), through the
Streamlit test client and the functions under it. The reviewer's page, and the prefix, are as
before."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from test_adjudication import APP, REPO, app, local  # noqa: F401 - fixture

from tradingbot.runtime import adjudication as A
from tradingbot.runtime import adjudication_rubric as R


def _script(name: str):
    spec = importlib.util.spec_from_file_location(f"{name}_guard_tests",
                                                  REPO / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


FOLDER = _script("hosted_listed_rehearsal_folder")
SEED = _script("hosted_acceptance_seed")
APPROVER, OWNER = "Approver.Local", "Owner.Reviewer"
ONE, TWO = "reviewer@example.invalid", "remote@example.invalid"
PREFIX_FORMS = ["s01a", "s02a", "s03a", "s05a", "s14a"]
LISTED_FORMS = ["s06a", "s14b", "s22a", "s22b", "s24a", "s29b"]
KINDS = ("title", "subheader", "text", "code", "caption", "info", "error", "warning", "success",
         "markdown", "metric", "selectbox", "radio", "button", "toggle", "expander")


@pytest.fixture
def folder(tmp_path) -> tuple[Path, dict]:
    base = tmp_path / "adjudication"
    return base, FOLDER.write(base)


def paste(base: Path, listed) -> None:
    path = base / "reviewers.toml"
    path.write_text("additional_sequences = [" + ", ".join(f'"{s}"' for s in listed) + "]\n"
                    + path.read_text())


def save(base: Path, login: str, item_id: str, *, after: bool, differ: bool = False) -> dict:
    """A reviewer's save as the local workspace stores it (the reviewers file's scope), with a
    note no other place holds (``marker``): the sentinel of that reading on a page."""
    reviewers = A.load_reviewers(base / "reviewers.toml")
    e = reviewers.entries[login.casefold()]
    who = A.Session(e.login, e.name, e.role, e.access, False, reviewers.scope)
    bundle = A.load_bundle(base / "bundle", A.FULL)
    records = A.read_annotations(base).records
    reading, verdicts, form = SEED._reading(bundle, item_id, after=after)
    if differ:  # another valid answer to a mapping question
        reading[next(f for f in R.MAPPING_FIELDS if reading.get(f) == "YES")] = "NO"
    notes = marker(item_id, len(records))
    item = bundle.items[item_id]
    _d, checks, _c = A.check_reading(bundle, item, A.clean_reading(reading, item, bundle),
                                     revealed=after, records=records, login=who.login,
                                     flags=form["flags"], confidence=form["confidence"],
                                     notes=notes)
    ind = A.latest_own_reading([r for r in records if r["phase"] == A.INDEPENDENT], item_id,
                               bundle, who.login)
    if after and not A._of(records, item_id, bundle.bundle_id, A.SYSTEM_SHOWN, who.login):
        A.mark_system_shown(base, bundle, who, item_id)
    return A.append_annotation(base, bundle, who, item_id=item_id,
                               phase=A.AFTER_REVEAL if after else A.INDEPENDENT, blind=True,
                               reading=reading, field_verdicts=verdicts, flags=form["flags"],
                               confidence=form["confidence"], notes=notes,
                               refers_to=ind["seq"] if after else None,
                               acknowledged_warnings=checks.warnings)


def marker(item_id: str, n: int) -> str:
    return f"sentinel note {item_id} {n} xq"


def finish(base: Path, login: str, *item_ids: str, differ: bool = False) -> None:
    """Independent readings of every form given, then each one's reading after the reveal."""
    for item_id in item_ids:
        save(base, login, item_id, after=False)
    for item_id in item_ids:
        save(base, login, item_id, after=True, differ=differ)


def pick(at, item_id: str):
    at.selectbox(key="aw_pick").set_value(item_id).run()
    assert not at.exception
    return at


def values(block) -> list[tuple[str, str]]:
    """Every element's kind and value (with a widget's options and label), in a block."""
    out = []
    for kind in KINDS:
        for e in block.get(kind):
            shown = [getattr(e, k, None) for k in ("label", "value", "options")]
            out.append((kind, repr(shown)))
    return out


def everything(at) -> str:
    return "\n".join(v for _k, v in values(at.main) + values(at.sidebar))


def state(at) -> dict:
    """The session's state, the held bundle apart."""
    return {k: v for k, v in at._session_state.filtered_state.items() if k != "aw_bundle"}


def secrets(base: Path, item_id: str) -> tuple[list[str], list[str]]:
    """(the field lines the page draws of a reading, the system's or a reviewer's: "timing: ",
    ...; the sentinel note of every reviewer's record of the form): none may reach a page that
    hides the form. Every save of this module carries a sentinel note (``marker``)."""
    bundle = A.load_bundle(base / "bundle", A.FULL)
    fields = [f"{f}: " for f in A.system_reading(bundle, bundle.items[item_id])]
    notes = [r["notes"] for r in A.read_annotations(base).records
             if r.get("item_id") == item_id and "sentinel note" in (r.get("notes") or "")]
    assert notes
    return fields, notes


def info_bundle_id(base: Path) -> str:
    return A.load_bundle(base / "bundle", A.RESTRICTED).bundle_id


# ------------------------------------------------------------------ the functions under the page


def test_who_the_owner_is_and_what_is_hidden(folder):
    base, info = folder
    paste(base, info["listed"])
    reviewers = A.load_reviewers(base / "reviewers.toml")
    assert A.owner_reviewer(reviewers) == OWNER
    bundle = A.load_bundle(base / "bundle", A.FULL)
    assert A.listed_forms(bundle, reviewers.scope) == LISTED_FORMS
    assert A.listed_forms(bundle, 5) == [] and A.listed_forms(bundle, A.scope_of(5, ["scs02"])) \
        == []  # a listed id inside the prefix is the prefix's
    hidden = A.hidden_from_the_approver(bundle, A.read_annotations(base).records,
                                        reviewers.scope, OWNER)
    assert hidden == set(LISTED_FORMS)
    assert A.hidden_from_the_approver(bundle, [], reviewers.scope, None) == set(LISTED_FORMS)
    stripped = A.without_system_readings(bundle, hidden)
    assert all(stripped.items[i]["ai"] is None and not stripped.items[i]["levels"]
               for i in hidden)
    assert all(stripped.items[i] is bundle.items[i] for i in PREFIX_FORMS)
    assert A.without_system_readings(bundle, frozenset()) is bundle


@pytest.mark.parametrize("change", ["a second local reviewer", "no local reviewer"])
def test_an_owner_identity_the_file_does_not_tell_hides_every_listed_form(folder, change):
    base, info = folder
    paste(base, info["listed"])
    path = base / "reviewers.toml"
    text = path.read_text()
    path.write_text(text.replace(f'"{TWO}"', '"Second.Local"') if change.startswith("a second")
                    else text.replace(f'"{OWNER}"', '"owner.reviewer@example.invalid"'))
    reviewers = A.load_reviewers(path)
    assert A.owner_reviewer(reviewers) is None


# ------------------------------------------------------------------ the page


def test_a_listed_form_is_hidden_until_the_owners_own_reading_after_the_reveal(
        monkeypatch, local, folder):  # noqa: F811
    base, info = folder
    paste(base, info["listed"])
    finish(base, ONE, "s06a")  # REMOTE-1 has read it, after the reveal too
    system, words = secrets(base, "s06a")
    at = pick(app(monkeypatch, base, APPROVER), "s06a")

    def hidden():
        shown = everything(at)
        assert not [x for x in system + words if x in shown], [x for x in system + words
                                                               if x in shown]
        assert not at.main.code and not at.radio  # no reading, no decision
        assert "scs06 1: instruction, hidden" in shown
        assert "Hidden until your own reading of THIS form after the reveal is saved (as " \
               f"{OWNER})" in shown
        held = at.session_state["aw_bundle"][1].items["s06a"]
        assert held["ai"] is None and not held["levels"] and not held["holds"]
        assert not [x for x in words if x in repr(state(at))]

    hidden()
    save(base, OWNER, "s06a", after=False)  # his own INDEPENDENT reading: still hidden
    at.run()
    hidden()
    save(base, OWNER, "s06a", after=True)  # his own AFTER_REVEAL: shown
    at.run()
    assert not at.exception and not at.error
    assert at.session_state["aw_bundle"][1].items["s06a"]["ai"] is not None  # loaded again
    assert any(c.value.startswith(system[0]) for c in at.main.code)  # the system's reading
    at.selectbox(key="aw_s06a_pick").set_value(
        A._of(A.read_annotations(base).records, "s06a", info_bundle_id(base), A.AFTER_REVEAL,
              ONE)[-1]["seq"]).run()
    assert words[-1] in everything(at)  # REMOTE-1's reading after the reveal, now shown
    chosen = at.selectbox(key="aw_s06a_pick").value
    assert at.radio(key=f"aw_s06a_appr_{chosen}_decision") is not None  # a decision is offered
    assert "scs06 1: instruction, awaiting" in everything(at)


def test_a_reveal_of_another_form_of_the_post_leaves_this_one_hidden(
        monkeypatch, local, folder):  # noqa: F811
    base, info = folder
    paste(base, info["listed"])
    finish(base, ONE, "s22a", "s22b")
    save(base, OWNER, "s22a", after=False)
    save(base, OWNER, "s22b", after=False)
    save(base, OWNER, "s22a", after=True)  # the post is revealed; only s22a is read after it
    system, words = secrets(base, "s22b")
    at = pick(app(monkeypatch, base, APPROVER), "s22b")
    shown = everything(at)
    assert not [x for x in system + words if x in shown] and not at.main.code
    assert at.session_state["aw_bundle"][1].items["s22b"]["ai"] is None
    pick(at, "s22a")
    assert at.main.code and "scs22 1: instruction, awaiting" in everything(at)
    assert "scs22x 1: instruction, hidden" in everything(at)


def test_nothing_moves_while_a_differing_listed_form_is_hidden(monkeypatch, local,  # noqa: F811
                                                               folder):
    """The statuses, the counts, the queue ("Next item not yet adjudicated") and every place:
    the same before and after two reviewers read a listed form differently. (The page has no
    differing count and no freeze gate: ``test_the_page_computes_no_freeze_and_offers_no_export``.)"""
    base, info = folder
    paste(base, info["listed"])

    def walk() -> list:
        at = app(monkeypatch, base, APPROVER)
        seen = [values(at.sidebar)]
        for _ in range(8):  # the queue, as the button walks it
            at.button(key="aw_next").click().run()
            seen.append((at.selectbox(key="aw_pick").value, values(at.main), values(at.sidebar)))
        for iid in LISTED_FORMS:
            seen.append((iid, values(pick(at, iid).main)))
        return seen

    before = walk()
    finish(base, ONE, "s06a", "s24a")
    finish(base, TWO, "s06a", "s24a", differ=True)
    records = A.rubric2(A.read_annotations(base).records)
    a, b = (A._of(records, "s06a", A.load_bundle(base / "bundle", A.FULL).bundle_id,
                  A.AFTER_REVEAL, who)[-1]["reading"] for who in (ONE, TWO))
    assert a != b  # they differ
    assert walk() == before


def test_the_prefix_is_as_before_with_and_without_the_list(monkeypatch, local,  # noqa: F811
                                                           folder):
    base, info = folder

    def views() -> dict:
        at = app(monkeypatch, base, APPROVER)
        out = {}
        for iid in PREFIX_FORMS:
            pick(at, iid)
            out[iid] = ([v for v in values(at.main) if "Scope: " not in v[1]],
                        {k: v for k, v in state(at).items()})
        statuses = [x for x in at.sidebar.expander[0].text[0].value.splitlines()
                    if x.split(" ")[0] in {"scs01", "scs02", "scs03", "scs05", "scs14"}]
        assert len(statuses) == 5
        return out, statuses

    without = views()
    paste(base, info["listed"])
    finish(base, ONE, "s06a")
    assert views() == without
    # and the reviewer's page is untouched by the guard (no hidden form for a reviewer)
    at = pick(app(monkeypatch, base, ONE), "s22a")
    shown = everything(at)
    assert ", hidden" not in shown and "Hidden until your own reading" not in shown
    assert "scs06 1: instruction, done" in shown


@pytest.mark.parametrize("change", ["a second local reviewer", "no local reviewer"])
def test_the_page_refuses_every_listed_form_when_it_cannot_tell_who_the_owner_is(
        monkeypatch, local, folder, change):  # noqa: F811
    base, info = folder
    paste(base, info["listed"])
    finish(base, ONE, "s06a")
    finish(base, OWNER, "s06a")  # his reading exists, but the file no longer tells it is his
    path = base / "reviewers.toml"
    text = path.read_text()
    if change == "a second local reviewer":
        path.write_text(text.replace(f'"{TWO}"', '"Second.Local"'))
    else:  # the owner's entry becomes an approver's
        k = text.index(f'login = "{OWNER}"')
        path.write_text(text[:k] + text[k:].replace('role = "REVIEWER"', 'role = "APPROVER"', 1))
    assert A.owner_reviewer(A.load_reviewers(path)) is None
    system, words = secrets(base, "s06a")
    at = pick(app(monkeypatch, base, APPROVER), "s06a")
    shown = everything(at)
    assert "the reviewers file does not tell which reviewer identity is yours" in shown
    assert not [x for x in system + words if x in shown] and not at.main.code
    rows = [x for x in at.sidebar.expander[0].text[0].value.splitlines()
            if x.split(" ")[0] in {"scs06", "scs14x", "scs22", "scs22x", "scs24", "scs29x"}]
    assert len(rows) == 6 and all(x.endswith(", hidden") for x in rows)
    pick(at, "s01a")
    assert at.main.code  # the prefix as before


@pytest.mark.parametrize("login", [APPROVER, OWNER, ONE])
def test_a_design_id_in_the_list_refuses_the_page(monkeypatch, local, folder,  # noqa: F811
                                                  login):
    base, info = folder
    paste(base, [*info["listed"], "scs04"])  # scs04: an unlisted DESIGN sequence of the folder
    at = app(monkeypatch, base, login)
    assert [e.value for e in at.error] == [
        "The adjudication bundle is refused (LISTED_SEQUENCE_IS_DESIGN)."]
    assert not at.main.code and "aw_bundle" not in at.session_state


def test_the_page_computes_no_freeze_and_offers_no_export():
    """By the code: the page writes only the annotation log, offers no download and computes no
    resolution, freeze or agreement (the freeze is the owner's script, outside the page)."""
    text = APP.read_text()
    for absent in ("download_button", "A.freeze(", "A.resolve(", "_all_readings", "file_uploader",
                   "open(", "write_bytes", "write_text"):
        assert absent not in text, absent
