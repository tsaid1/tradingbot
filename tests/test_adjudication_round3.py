"""Round 3 of the explicit list (orchestration/reviews/api/explicit-list/reply_3.md), the parts that
need no database, on the invented rehearsal folder (``scripts/hosted_listed_rehearsal_folder.py``)
and the demo bundle: the freeze that refuses while listed forms are hidden from the owner (G2), an
approval beside a hidden earlier sibling (G3), the blind-first switch turned off after an
independent reading (G5), the CHECK allow-list, and a reading after the reveal stored not blind
only after the reveal (the core's marker rule)."""
from __future__ import annotations

import contextlib
import dataclasses
import importlib.util
import io
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_adjudication import (  # noqa: F401
    DEMO,
    MAPPING_YES,
    REPO,
    app,
    fill,
    local,
    pick,
    rewrite,
    save,
    valid,
)
from test_adjudication_listed_guard import APPROVER, ONE, OWNER, TWO, finish, paste, values
from test_adjudication_listed_guard import save as save_as

from tradingbot.runtime import adjudication as A
from tradingbot.runtime import adjudication_rubric as R


def _script(name: str):
    spec = importlib.util.spec_from_file_location(f"{name}_round3_tests",
                                                  REPO / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


FOLDER = _script("hosted_listed_rehearsal_folder")
FREEZE = _script("adjudication_freeze")


@pytest.fixture
def demo(tmp_path) -> Path:
    return DEMO.write_demo(tmp_path / "demo")


@pytest.fixture
def folder(tmp_path) -> tuple[Path, dict]:
    base = tmp_path / "adjudication"
    return base, FOLDER.write(base)


def session(base: Path, login: str) -> A.Session:
    reviewers = A.load_reviewers(base / "reviewers.toml")
    e = reviewers.entries[login.casefold()]
    return A.Session(e.login, e.name, e.role, e.access, False, reviewers.scope)


def freeze(*argv) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = FREEZE.main([str(a) for a in argv])
    return code, out.getvalue(), err.getvalue()


# ------------------------------------------------------------------ G2: the freeze


def test_the_freeze_refuses_while_a_hidden_listed_form_carries_another_reading(folder):
    """The freeze lives in the product (``scripts/adjudication_freeze.py``, ``A.freeze``)."""
    base, info = folder
    assert freeze("freeze", "--dir", base)[0] == 0  # no list: as before
    paste(base, info["listed"])
    assert freeze("freeze", "--dir", base)[0] == 0  # listed, but nothing of another login
    save_as(base, OWNER, "s06a", after=False)  # the owner's own reading: never a reason
    assert freeze("freeze", "--dir", base)[0] == 0
    A.mark_system_shown(base, A.load_bundle(base / "bundle", A.FULL), session(base, TWO),
                        "s06a")  # a marker of REMOTE-2 is no reading: never a reason
    assert freeze("freeze", "--dir", base)[0] == 0
    finish(base, ONE, "s06a")  # REMOTE-1 reads a form hidden from the owner
    held = sorted(p.name for p in (base / "versions").iterdir())
    assert freeze("freeze", "--dir", base) == (2, "", "refused: FREEZE_WOULD_REVEAL_LISTED\n")
    assert sorted(p.name for p in (base / "versions").iterdir()) == held  # nothing written
    with pytest.raises(A.AdjudicationError, match="^FREEZE_WOULD_REVEAL_LISTED$"):
        A.freeze(base)
    code, out, _err = freeze("freeze", "--dir", base, "--reveal-listed")  # the override
    assert code == 0 and out.startswith("frozen ground_truth_v5.jsonl: ")
    save_as(base, OWNER, "s06a", after=True)  # the owner has read it: nothing hidden carries one
    assert freeze("freeze", "--dir", base)[0] == 0


def test_the_freeze_refuses_when_the_owner_cannot_be_told(folder):
    base, info = folder
    paste(base, info["listed"])
    finish(base, ONE, "s06a")
    finish(base, OWNER, "s06a")
    path = base / "reviewers.toml"
    path.write_text(path.read_text().replace(f'"{TWO}"', '"Second.Local"'))  # two local reviewers
    assert freeze("freeze", "--dir", base)[::2] == (2, "refused: FREEZE_WOULD_REVEAL_LISTED\n")


# ------------------------------------------------------------------ G3: beside a hidden sibling


def test_an_amend_beside_a_hidden_earlier_sibling(monkeypatch, local, folder):  # noqa: F811
    """s22a and s22b share a post; the owner has read s22b after the reveal, not s22a. On s22b
    the approver's checks read no other form's system reading: an approval (ACCEPT, RETURN,
    AMEND) gives the same record, or the same refusal, with the page's bundle (s22a's system
    reading removed) as with the full one, and the same warnings. Decided by the code: equal."""
    base, info = folder
    paste(base, info["listed"])
    finish(base, ONE, "s22a", "s22b")
    save_as(base, OWNER, "s22a", after=False)
    save_as(base, OWNER, "s22b", after=False)
    save_as(base, OWNER, "s22b", after=True)
    full = A.load_bundle(base / "bundle", A.FULL)
    order = [f["item_id"] for f in A.post_forms(full, full.items["s22b"])]
    assert order.index("s22a") < order.index("s22b")  # the hidden form comes first
    records = A.read_annotations(base).records
    approver = session(base, APPROVER)
    hidden = A.hidden_from_the_approver(full, records, approver.scope, OWNER)
    assert "s22a" in hidden and "s22b" not in hidden
    page = A.without_system_readings(full, hidden)
    assert page.items["s22a"]["ai"] is None
    reviewed = [r for r in records if r["item_id"] == "s22b" and r["phase"] == A.AFTER_REVEAL
                and r["annotator"]["login"] == ONE][-1]
    item = full.items["s22b"]

    def warnings(bundle, amended):
        rows = [r["row"] for r in reviewed["reading"].get(A.LEVELS, [])]
        ctx = A.form_context(bundle, item, revealed=True, rows=rows,
                             earlier_positions=A.earlier_positions(records, bundle, item, ONE))
        merged = A.merge_amendment(reviewed["reading"], amended, ctx)
        checks = R.validate(merged, ctx, flags=reviewed["flags"],
                            confidence=reviewed["confidence"], notes=reviewed["notes"],
                            required=A.amendment_required(reviewed["reading"], merged, amended,
                                                          ctx))
        return checks.blocking, checks.warnings

    other = next(t for t in A.TIMINGS if t != reviewed["reading"].get("timing"))
    now = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    stored = 0
    for decision, amended in (("ACCEPT", {}), ("RETURN", {}), ("AMEND", {"timing": other}),
                              ("AMEND", {"family": reviewed["reading"].get("family")})):
        if decision == "AMEND":
            assert warnings(page, amended) == warnings(full, amended)
            ack = list(warnings(full, amended)[1])
        else:
            ack = []

        def attempt(bundle, decision=decision, amended=amended, ack=ack):
            try:
                return A.build_annotation(records, bundle, approver, item_id="s22b",
                                          phase=A.APPROVAL, blind=False, reading=amended,
                                          refers_to=reviewed["seq"], outcome=decision,
                                          notes="invented", acknowledged_warnings=ack, now=now)
            except A.AdjudicationError as exc:
                return exc.code

        assert attempt(page) == attempt(full), decision
        stored += isinstance(attempt(full), dict)
    assert stored >= 2  # ACCEPT and RETURN at least are records
    # The page itself: s22b's AMEND form beside the hidden s22a draws, and nothing stops.
    at = pick(app(monkeypatch, base, APPROVER), "s22b")
    chosen = at.selectbox(key="aw_s22b_pick").value
    at.radio(key=f"aw_s22b_appr_{chosen}_decision").set_value("AMEND").run()
    assert not at.exception and not [e for e in at.error if "stopped" in str(e.value)]
    assert "scs22 1: instruction, hidden" in "\n".join(v for _k, v in values(at.sidebar))


# ------------------------------------------------------------------ G5: the switch off


def test_switch_off_after_an_independent_reading(monkeypatch, local, demo):  # noqa: F811
    """The documented "switch off" writes ``blind: false`` only for a form without an independent
    reading: once one is saved, the reading after the reveal refers to it and is stored blind."""
    b = A.load_bundle(demo / "bundle", A.FULL)
    at = pick(app(monkeypatch, demo, "reviewer@example.invalid"), "i06")
    fill(at, "aw_i06_ind", valid(b, "i06"))
    save(at, "aw_i06_ind", "LOW")
    [ind] = [r for r in A.read_annotations(demo).records if r["phase"] == A.INDEPENDENT]
    at.toggle(key="aw_blind").set_value(False).run()  # the switch off, AFTER the reading
    at = pick(at, "i06")
    prefix = f"aw_i06_after_{ind['seq']}"
    fill(at, prefix, valid(b, "i06", **MAPPING_YES))
    save(at, prefix, "LOW")
    [after] = [r for r in A.read_annotations(demo).records if r["phase"] == A.AFTER_REVEAL]
    assert (after["blind"], after["refers_to"]) == (True, ind["seq"])


# ------------------------------------------------------------------ the CHECK allow-list


def test_only_check_sequences_may_be_listed(folder):
    base, info = folder
    b = A.load_bundle(base / "bundle", A.FULL)
    scope = A.scope_of(5, info["listed"])

    def with_set(value, bundle=b):
        return dataclasses.replace(bundle, sequences=[
            {**s, "set": value} if s["sequence_id"] == "scs06" else s for s in bundle.sequences])

    assert A.ordered(b, scope)  # the prefix's own sequences are DESIGN here: never checked
    for value, code in ((None, "NOT_CHECK"), ("Design", "NOT_CHECK"), ("OTHER", "NOT_CHECK"),
                        ("DESIGN", "IS_DESIGN")):
        with pytest.raises(A.AdjudicationError, match=f"^LISTED_SEQUENCE_{code}$"):
            A.ordered(with_set(value), scope)
    assert A.listed_by_set(with_set(None), scope) == (5, 0, 1, 0)  # still counted, first
    assert b.carries_sets  # the local bundle's sequences file names the sets
    published = dataclasses.replace(b, carries_sets=False, root=None)  # a publication's shape
    assert A.ordered(dataclasses.replace(published, sequences=[
        {**s, "set": None} for s in b.sequences]), scope)
    with pytest.raises(A.AdjudicationError, match="^LISTED_SEQUENCE_IS_DESIGN$"):
        A.ordered(with_set("DESIGN", published), scope)


@pytest.mark.parametrize("login", [APPROVER, OWNER])
def test_a_listed_sequence_of_no_set_refuses_the_page(monkeypatch, local, folder,  # noqa: F811
                                                      login):
    base, info = folder
    rewrite(base / "bundle" / "sequences.jsonl", lambda rows: [
        {k: v for k, v in r.items() if k != "set"} if r["sequence_id"] == "scs06" else r
        for r in rows])
    paste(base, info["listed"])
    at = app(monkeypatch, base, login)
    assert [e.value for e in at.error] == [
        "The adjudication bundle is refused (LISTED_SEQUENCE_NOT_CHECK)."]


# ------------------------------------------------------------------ the marker rule


def test_not_blind_only_after_the_reveal(folder):
    """``blind: false`` needs this login's SYSTEM_SHOWN marker on a form of the post (the reveal
    came first); a sibling's marker is enough (a form that entered the scope after its post was
    revealed). Applied when a record is built or appended only."""
    base, info = folder
    paste(base, info["listed"])
    bundle = A.load_bundle(base / "bundle", A.FULL)

    def after(login, item_id):
        who = session(base, login)
        reading, verdicts, form = FOLDER_SEED._reading(bundle, item_id, after=True)
        records = A.read_annotations(base).records
        _d, checks, _c = A.check_reading(bundle, bundle.items[item_id], A.clean_reading(
            reading, bundle.items[item_id], bundle), revealed=True, records=records,
            login=who.login, flags=form["flags"], confidence=form["confidence"],
            notes=form["notes"])
        return A.append_annotation(base, bundle, who, item_id=item_id, phase=A.AFTER_REVEAL,
                                   blind=False, reading=reading, field_verdicts=verdicts,
                                   flags=form["flags"], confidence=form["confidence"],
                                   notes=form["notes"], acknowledged_warnings=checks.warnings)

    with pytest.raises(A.AdjudicationError, match="^NOT_BLIND_WITHOUT_A_REVEAL$"):
        after(TWO, "s06a")  # REMOTE-2 never saw s06's system reading
    A.mark_system_shown(base, bundle, session(base, TWO), "s06a")
    assert after(TWO, "s06a")["blind"] is False
    # s14b: REMOTE-1's marker is on s14a only (the prefix's reveal), and it is enough.
    assert not A._of(A.read_annotations(base).records, "s14b", bundle.bundle_id,
                     A.SYSTEM_SHOWN, ONE)
    assert after(ONE, "s14b")["blind"] is False


FOLDER_SEED = _script("hosted_acceptance_seed")
