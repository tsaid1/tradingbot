"""A reopened assessment shows the judgments the reviewer saved. After the reveal a reviewer
judges each of the system's answers; the form pre-selects one by the rubric's rule and says
"Pre-set to ...". Once the assessment is saved, the form opened again (with nothing posted, no
draft) selects the STORED judgments, as the reviewer's own (no "Pre-set" note), so that saving it
again without changing an answer stores the same reading and the same judgments. Everything else
is as before: a first assessment is pre-set by the rule (the same bytes as at 2bf2182), a changed
answer starts its judgment from the rule again, the round trips and drafts carry what the page
holds, fixed judgments stay fixed, and nothing of the system exists before the reveal (the same
bytes as at 2bf2182). INVENTED data."""

from __future__ import annotations

import functools
import json
import re
import subprocess
import sys
import types
from datetime import UTC, datetime

from _history import missing as history_missing
from hosted_pg import fresh_database
from hosted_web_site import (  # noqa: F401 - fixtures
    FIRST,
    REPO,
    Site,
    dsn,
    scenario_reading,
    site,
    store,
)
from reviewer_web import forms as F
from reviewer_web import wording as W

from tradingbot.runtime import adjudication as A
from tradingbot.runtime import adjudication_rubric as R

BASE = "2bf2182"  # what production runs: the code before this fix
FRAGMENT = {"X-Fragment": "form"}
PRESET_NOTE = 'class="note preset"'


# ------------------------------------------------------------------ helpers


@functools.cache
def _baseline_app():
    """``reviewer_web.app`` and ``reviewer_web.forms`` as they were at ``BASE`` (read from git),
    the rest of the package as it is: the application before this fix, to compare bytes with."""
    def load(name: str):
        out = subprocess.run(["git", "show", f"{BASE}:hosted/reviewer_web/{name}.py"], cwd=REPO,
                             capture_output=True, text=True, check=False)
        if out.returncode:
            history_missing(f"the commit {BASE}")
        module = types.ModuleType(f"reviewer_web._at_{BASE}_{name}")
        module.__package__ = "reviewer_web"
        module.__file__ = str(REPO / "hosted" / "reviewer_web" / f"{name}.py")  # its templates
        sys.modules[module.__name__] = module
        exec(compile(out.stdout, module.__file__, "exec"), module.__dict__)  # noqa: S102
        return module

    forms, app = load("forms"), load("app")
    app.F = forms
    return app


def _same(text: str) -> str:
    """A page without what differs between two sessions: the session's token, the page's key."""
    text = re.sub(r'name="_csrf" value="[0-9a-f]{64}"', 'name="_csrf" value="<csrf>"', text)
    return re.sub(r'name="_key" value="[^"]+"', 'name="_key" value="<key>"', text)


def _fieldset(text: str, name: str) -> str:
    """The markup of one judgment (``v.<name>``): its tag input to the end of its fieldset."""
    found = re.search(r'<input type="hidden" name="vt\.' + re.escape(name)
                      + r'" value="[0-9a-f]{8}">(.*?)</fieldset>', text, re.DOTALL)
    assert found, name
    return found.group(1)


def _checked(text: str, name: str) -> str:
    """The judgment chosen in a page or a fragment ("" when none)."""
    found = re.search(r'<input type="radio" name="v\.' + re.escape(name)
                      + r'" id="[^"]*" value="([A-Z_]+)" checked>', text)
    return found.group(1) if found else ""


def _judgment(text: str, name: str) -> tuple[str, bool]:
    """(the chosen judgment, whether it carries a "Pre-set to ..." note) of ``v.<name>``."""
    part = _fieldset(text, name)
    return _checked(text, name), PRESET_NOTE in part


def _after(site, item_id: str | None = None) -> list[dict]:  # noqa: F811
    return [r for r in site.records(FIRST) if r["phase"] == A.AFTER_REVEAL
            and (item_id is None or r["item_id"] == item_id)]


def _assess_with_unsure(b) -> None:
    """i07 after the reveal: the side and the price row n:1 (both pre-set to "Yes, the system
    is right") judged "Unsure" by hand, saved."""
    b.review("i07", after=False)
    shown = b.shown
    assert _judgment(shown.text, "side") == ("CONFIRM", True)
    assert _judgment(shown.text, "row.n:1") == ("CONFIRM", True)
    b.set({"v.side": "UNSURE"})
    shown = b.set({"v.row.n:1": "UNSURE"})
    assert _judgment(shown.text, "side") == ("UNSURE", False)
    assert "Saved." in b.save(confidence="HIGH", notes="first assessment").text


# ------------------------------------------------------------------ R1, R2: the owner's example


def test_a_saved_unsure_is_shown_on_reopening_and_kept_by_a_save_without_edits(site):  # noqa: F811
    b = site.browser().sign_in(FIRST)
    _assess_with_unsure(b)
    [first] = _after(site)
    assert first["field_verdicts"]["side"] == "UNSURE"
    assert first["field_verdicts"][A.LEVELS]["n:1"] == "UNSURE"
    # Reopened from the dashboard: the saved judgments, as the reviewer's own, every one of them.
    assert "/form/i07" in b.get("/").get_data(as_text=True)
    shown = b.open("i07")
    assert _judgment(shown.text, "side") == ("UNSURE", False)
    assert _judgment(shown.text, "row.n:1") == ("UNSURE", False)
    assert _judgment(shown.text, "action") == ("CONFIRM", False)  # saved as pre-set: now theirs
    assert PRESET_NOTE not in shown.text and "ui.vp." not in shown.text
    assert not any(n.startswith("ui.vp.") for n in shown.names)
    # Save without changing anything: the form asks only the confidence again (flags,
    # confidence and notes are given anew at every save, as before).
    refused = b.press_save(follow=False)
    assert refused.status == 422 and "field-confidence" in refused.text
    assert _judgment(refused.text, "side") == ("UNSURE", False)
    assert "Saved." in b.save(confidence="HIGH", notes="first assessment").text
    one, two = _after(site)
    assert (two["reading"], two["field_verdicts"]) == (one["reading"], one["field_verdicts"])
    assert two["field_verdicts"]["side"] == "UNSURE"
    assert set(two) == set(one)  # the record keeps its shape
    # And again: still "Unsure".
    shown = b.open("i07")
    assert _judgment(shown.text, "side") == ("UNSURE", False)
    assert _judgment(shown.text, "row.n:1") == ("UNSURE", False)


# ------------------------------------------------------------------ R3


def test_a_changed_answer_starts_its_judgment_from_the_rule_again(site):  # noqa: F811
    """R3b: on a reopened form a changed answer's judgment is the rule's pre-set for the new
    answer (a judgment belongs to the answer it was given for); untouched ones stay."""
    b = site.browser().sign_in(FIRST)
    _assess_with_unsure(b)
    b.open("i07")
    shown = b.set({"side": "LONG"})
    assert _judgment(shown.text, "side") == ("CORRECT", True)
    assert shown.value("ui.vp.side") == "CORRECT"
    assert _judgment(shown.text, "row.n:1") == ("UNSURE", False)
    assert _judgment(shown.text, "action") == ("CONFIRM", False)
    # Back to the saved answer: the saved judgment again, as the reviewer's own.
    shown = b.set({"side": "SHORT"})
    assert _judgment(shown.text, "side") == ("UNSURE", False)
    assert _judgment(shown.text, "row.n:1") == ("UNSURE", False)
    # A changed row: its judgment starts from the rule; the side stays as it is now.
    b.set({"v.side": "UNSURE"})
    shown = b.set({"lv.n:1.exactness": "APPROXIMATE"})
    assert _judgment(shown.text, "row.n:1")[1] is True
    assert _judgment(shown.text, "side") == ("UNSURE", False)
    pre = _checked(shown.text, "row.n:1")
    assert "Saved." in b.save(confidence="LOW").text
    rec = _after(site)[-1]
    assert rec["field_verdicts"]["side"] == "UNSURE"
    assert rec["field_verdicts"][A.LEVELS]["n:1"] == pre


def test_round_trips_keep_stored_and_hand_changed_judgments(site):  # noqa: F811
    """R3c: the whole page and the fragment keep a stored judgment; one changed after reopening
    (also to the rule's own pre-set) is kept through further round trips and the save."""
    b = site.browser().sign_in(FIRST)
    _assess_with_unsure(b)
    b.open("i07")
    shown = b.set({"notes": "a round trip"})
    assert _judgment(shown.text, "side") == ("UNSURE", False)
    fragment = b.post("/form/i07/state", shown.data(), headers=FRAGMENT)
    text = fragment.get_data(as_text=True)
    assert fragment.headers["X-Fragment"] == "form"
    assert _judgment(text, "side") == ("UNSURE", False)
    assert _judgment(text, "row.n:1") == ("UNSURE", False)
    # Changed after reopening: to "No, my answer is right", and the row to the pre-set itself.
    b.set({"v.side": "CORRECT"})
    shown = b.set({"v.row.n:1": "CONFIRM"})
    shown = b.set({"notes": "another round trip"})
    assert _judgment(shown.text, "side") == ("CORRECT", False)
    assert _judgment(shown.text, "row.n:1") == ("CONFIRM", False)
    text = b.post("/form/i07/state", shown.data(), headers=FRAGMENT).get_data(as_text=True)
    assert _judgment(text, "side") == ("CORRECT", False)
    assert "Saved." in b.save(confidence="MEDIUM").text
    rec = _after(site)[-1]
    assert rec["field_verdicts"]["side"] == "CORRECT"
    assert rec["field_verdicts"][A.LEVELS]["n:1"] == "CONFIRM"
    shown = b.open("i07")
    assert _judgment(shown.text, "side") == ("CORRECT", False)
    assert _judgment(shown.text, "row.n:1") == ("CONFIRM", False)


def test_a_draft_of_a_reopened_form_holds_what_its_page_held(site):  # noqa: F811
    """R3d: a draft keeps the judgments its page posted. A round trip of a reopened form keeps
    the stored ones (without a "Pre-set" mark), a judgment changed on it stays changed; the
    draft, reopened on another device, shows exactly that; saving it ends it."""
    b = site.browser().sign_in(FIRST)
    _assess_with_unsure(b)
    b.open("i07")
    b.set({"v.side": "CORRECT"})
    [fields] = site.sql("SELECT fields FROM draft WHERE item_id = 'i07'")[0]
    kept = dict(fields if isinstance(fields, list) else json.loads(fields))
    assert kept["v.side"] == "CORRECT" and kept["v.row.n:1"] == "UNSURE"
    assert "ui.vp.side" not in kept and "ui.vp.row.n:1" not in kept
    other = site.browser().sign_in(FIRST)
    shown = other.open("i07")
    assert "Draft kept" in shown.text
    assert _judgment(shown.text, "side") == ("CORRECT", False)
    assert _judgment(shown.text, "row.n:1") == ("UNSURE", False)
    assert "Saved." in other.save(confidence="HIGH").text
    assert site.sql("SELECT count(*) FROM draft WHERE item_id = 'i07'") == [(0,)]
    rec = _after(site)[-1]
    assert rec["field_verdicts"]["side"] == "CORRECT"
    assert rec["field_verdicts"][A.LEVELS]["n:1"] == "UNSURE"


def test_judgments_the_form_fixes_stay_fixed(tmp_path, store, dsn):  # noqa: F811
    """R3e: "doesn't apply" and a number the system did not read stay as the form fixes them."""
    def edit(base):
        path = base / "bundle" / "items.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        for row in rows:
            if row["item_id"] == "s01a":
                row["ai"]["levels"] = row["ai"]["levels"][:2]  # the target 75: not read
        path.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows))
        manifest = base / "bundle" / "manifest.json"
        data = json.loads(manifest.read_text())
        data["bundle_id"] = A.bundle_digest(base / "bundle")
        manifest.write_text(json.dumps(data, indent=1) + "\n")

    site = Site(tmp_path, store, dsn, edit=edit)  # noqa: F811
    b = site.browser().sign_in(FIRST)
    reading, form = scenario_reading(site.bundle, "s01a")
    b.open("s01a")
    b.fill(reading)
    b.save(confidence=form["confidence"], flags=form["flags"], notes=form["notes"])
    answers = {n: "YES" for n in R.MAPPING_FIELDS if n in b.shown.names}
    if answers:
        b.set(answers)
    assert "Saved." in b.save().text
    shown = b.open("s01a")
    assert F.NOT_READ_TEXT in shown.plain and shown.value("v.row.n:2") is None
    first = _after(site)[-1]
    assert first["field_verdicts"][A.LEVELS]["n:2"] == A.NOT_READ
    assert "Saved." in b.save().text
    second = _after(site)[-1]
    assert second["field_verdicts"] == first["field_verdicts"]
    # i07: the questions that don't apply keep their fixed judgment on reopening.
    b.review("i07", after=False)
    assert "Saved." in b.save().text
    fixed = {f for f, v in _after(site, "i07")[-1]["field_verdicts"].items()
             if v == R.VERDICT_NOT_APPLICABLE}
    assert fixed
    shown = b.open("i07")
    assert W.VERDICT_FIXED in shown.plain and not {f"v.{f}" for f in fixed} & shown.names
    assert "Saved." in b.save().text
    one, two = _after(site, "i07")
    assert one["field_verdicts"] == two["field_verdicts"]


def test_an_answer_changed_and_changed_back_brings_back_the_saved_judgment(site):  # noqa: F811
    """The browser tester's sequence on a reopened assessment (a cell of price row 1 and the
    side): a changed answer is pre-set by the rule with its note; changed back, the saved
    "Unsure" is chosen again as the reviewer's own, through the page and the fragment; the
    draft the round trips kept shows it in a new session; the save keeps it."""
    b = site.browser().sign_in(FIRST)
    _assess_with_unsure(b)
    shown = b.open("i07")
    was = shown.value("lv.n:1.exactness")
    shown = b.set({"lv.n:1.exactness": "APPROXIMATE" if was != "APPROXIMATE" else "EXACT"})
    assert _judgment(shown.text, "row.n:1")[1] is True
    assert shown.value("ui.vp.row.n:1") == _checked(shown.text, "row.n:1")
    shown = b.set({"side": "LONG"})
    assert _judgment(shown.text, "side") == ("CORRECT", True)
    text = b.post("/form/i07/state", shown.data(), headers=FRAGMENT).get_data(as_text=True)
    assert _judgment(text, "row.n:1")[1] is True and _judgment(text, "side") == ("CORRECT", True)
    shown = b.set({"lv.n:1.exactness": was})
    assert _judgment(shown.text, "row.n:1") == ("UNSURE", False)
    assert shown.value("ui.vp.row.n:1") is None
    text = b.post("/form/i07/state", shown.data(), headers=FRAGMENT).get_data(as_text=True)
    assert _judgment(text, "row.n:1") == ("UNSURE", False)
    shown = b.set({"side": "SHORT"})
    assert _judgment(shown.text, "side") == ("UNSURE", False)
    assert shown.value("ui.vp.side") is None
    # The draft kept by those round trips, in a new session (after signing out).
    b.post("/sign-out", {"_csrf": b.csrf()})
    other = site.browser().sign_in(FIRST)
    shown = other.open("i07")
    assert "Draft kept" in shown.text
    assert _judgment(shown.text, "row.n:1") == ("UNSURE", False)
    assert _judgment(shown.text, "side") == ("UNSURE", False)
    assert "Saved." in other.save(confidence="HIGH").text
    one, two = _after(site)
    assert two["reading"] == one["reading"] and two["field_verdicts"] == one["field_verdicts"]
    assert two["field_verdicts"][A.LEVELS]["n:1"] == "UNSURE"


def test_another_judgment_picked_on_a_reopened_form_wins(site):  # noqa: F811
    """On a reopened form the reviewer picks another judgment for the same answer: it is
    posted with that answer's tag and wins over the stored one, through the page and fragment
    round trips, the kept draft and the save."""
    b = site.browser().sign_in(FIRST)
    _assess_with_unsure(b)
    b.open("i07")
    shown = b.set({"v.row.n:1": "CORRECT"})
    shown = b.set({"notes": "a round trip"})
    assert _judgment(shown.text, "row.n:1") == ("CORRECT", False)
    text = b.post("/form/i07/state", shown.data(), headers=FRAGMENT).get_data(as_text=True)
    assert _judgment(text, "row.n:1") == ("CORRECT", False)
    other = site.browser().sign_in(FIRST)
    shown = other.open("i07")
    assert "Draft kept" in shown.text and _judgment(shown.text, "row.n:1") == ("CORRECT", False)
    assert _judgment(shown.text, "side") == ("UNSURE", False)
    assert "Saved." in other.save(confidence="HIGH").text
    rec = _after(site)[-1]
    assert rec["field_verdicts"][A.LEVELS]["n:1"] == "CORRECT"
    assert rec["field_verdicts"]["side"] == "UNSURE"


# ------------------------------------------------------------- R4: judgments that no longer fit


def test_stored_judgments_that_do_not_fit_are_not_forced(site):  # noqa: F811
    """A stored assessment without a judgment for a question now compared, or with something
    other than one of the three judgments: that question is pre-set by the rule. A judgment for
    a question not compared now is not used."""
    b = site.browser().sign_in(FIRST)
    _assess_with_unsure(b)
    bundle, item = site.bundle, site.bundle.items["i07"]
    session, records = site.reviewers[FIRST].session(), site.records(FIRST)
    rec = _after(site)[-1]

    def build(verdicts):
        return F.build(bundle, item, records, session, phase=A.AFTER_REVEAL,
                       system=A.system_reading(bundle, item), defaults=rec["reading"],
                       assessed={**rec, "field_verdicts": verdicts})

    stored = rec["field_verdicts"]
    pre = F.build(bundle, item, records, session, phase=A.AFTER_REVEAL,
                  system=A.system_reading(bundle, item), defaults=rec["reading"]).verdicts
    assert build(stored).verdicts == stored
    assert pre["side"] == "CONFIRM" and pre[A.LEVELS]["n:1"] == "CONFIRM"
    odd = {k: v for k, v in stored.items() if k != "side"}
    odd.update({"action": R.VERDICT_NOT_APPLICABLE, "not_a_question": "UNSURE",
                A.LEVELS: {"n:1": "MAYBE", "n:9": "UNSURE"}})
    got = build(odd).verdicts
    assert got["side"] == "CONFIRM" and got["action"] == pre["action"]
    assert got[A.LEVELS] == {**stored[A.LEVELS], "n:1": pre[A.LEVELS]["n:1"]}
    assert "not_a_question" not in got
    assert build(None).verdicts == pre  # no judgments stored at all


def _assess(b, item_id: str, changes: dict) -> None:
    shown = b.open(item_id)
    b.set({n: "YES" for n in R.MAPPING_FIELDS if n in shown.names})
    if changes:
        b.set(changes)
    assert "Saved." in b.save().text, b.shown.visible()[-600:]


def test_a_later_save_of_the_earlier_form_keeps_each_judgment_whose_answer_stayed(
        site):  # noqa: F811
    """s14a and s14b are the two forms of one post. s14b is assessed while s14a's assessment
    puts s14a in GOLD, s14b's own market: s14b's position is then not compared (no judgment),
    and its side (an answer of s14b alone) is judged "Unsure". s14a's assessment is saved again
    in CRUDE: s14b's position is compared again. Reopened, s14b shows the "Unsure" as saved (its
    answer did not change) and pre-sets the position, which has no stored judgment, by the rule
    with its note; saving it again with only the confidence chosen keeps the "Unsure"."""
    b = site.browser().sign_in(FIRST)
    b.review("s14a", after=False)
    b.review("s14b", after=False)
    _assess(b, "s14a", {"family": "GOLD"})
    _assess(b, "s14b", {"v.side": "UNSURE"})
    [first] = _after(site, "s14b")
    assert first["field_verdicts"]["side"] == "UNSURE"
    assert "position_state" not in first["field_verdicts"]
    shown = b.open("s14b")
    assert _judgment(shown.text, "side") == ("UNSURE", False)
    assert shown.value("v.position_state") is None
    # s14a saved again with another reading: s14b's context changes.
    _assess(b, "s14a", {"family": "CRUDE"})
    shown = b.open("s14b")
    assert _judgment(shown.text, "side") == ("UNSURE", False)
    assert _judgment(shown.text, "position_state") == ("CONFIRM", True)
    assert _judgment(shown.text, "action") == ("CONFIRM", False)  # its answer stayed: stored
    assert "Saved." in b.save(confidence="HIGH").text
    second = _after(site, "s14b")[-1]
    assert second["reading"] == first["reading"]
    assert second["field_verdicts"]["side"] == "UNSURE"
    assert second["field_verdicts"]["position_state"] == "CONFIRM"
    assert {k: v for k, v in second["field_verdicts"].items() if k in first["field_verdicts"]} \
        == first["field_verdicts"]
    shown = b.open("s14b")
    assert _judgment(shown.text, "side") == ("UNSURE", False)
    assert _judgment(shown.text, "position_state") == ("CONFIRM", False)


def test_a_judgment_whose_stored_answer_differs_is_pre_set(site):  # noqa: F811
    """The comparison itself: a stored judgment is used only where the stored reading's answer
    (a question's value, a row's cells) equals the answer the form shows now."""
    b = site.browser().sign_in(FIRST)
    _assess_with_unsure(b)
    bundle, item = site.bundle, site.bundle.items["i07"]
    session, records = site.reviewers[FIRST].session(), site.records(FIRST)
    rec = _after(site)[-1]
    then = json.loads(json.dumps(rec["reading"]))
    then["side"] = "LONG" if then["side"] != "LONG" else "SHORT"
    for row in then[A.LEVELS]:
        if row["row"] == "n:1":
            row["exactness"] = "APPROXIMATE" if row["exactness"] != "APPROXIMATE" else "EXACT"
    got = F.build(bundle, item, records, session, phase=A.AFTER_REVEAL,
                  system=A.system_reading(bundle, item), defaults=rec["reading"],
                  assessed={**rec, "reading": then}).verdicts
    assert got["side"] == "CONFIRM" and got[A.LEVELS]["n:1"] == "CONFIRM"
    assert got[A.LEVELS]["n:0"] == rec["field_verdicts"][A.LEVELS]["n:0"]
    assert got["action"] == rec["field_verdicts"]["action"]


# ------------------------------------------------------------------ R5: a returned assessment


def test_a_returned_assessment_opens_with_the_saved_judgments(site):  # noqa: F811
    """The approver returned the assessment: the form opens with the latest answers (as
    before) AND the latest judgments, as the reviewer's own. Correcting an answer starts that
    judgment from the rule; the corrected save ends the return and keeps the other judgments."""
    b = site.browser().sign_in(FIRST)
    _assess_with_unsure(b)
    site.return_reading(FIRST, "i07", "Look at row 1 again.")
    shown = b.open("i07")
    assert "The approver returned your assessment for changes." in shown.text
    assert _judgment(shown.text, "side") == ("UNSURE", False)
    assert _judgment(shown.text, "row.n:1") == ("UNSURE", False)
    assert PRESET_NOTE not in shown.text
    shown = b.set({"lv.n:1.exactness": "APPROXIMATE"})
    assert _judgment(shown.text, "row.n:1")[1] is True
    assert _judgment(shown.text, "side") == ("UNSURE", False)
    pre = _checked(shown.text, "row.n:1")
    done = b.save(confidence="MEDIUM", notes="corrected after the return")
    assert "Saved." in done.text and "RETURNED" not in done.text
    rec = _after(site)[-1]
    assert rec["field_verdicts"]["side"] == "UNSURE"
    assert rec["field_verdicts"][A.LEVELS]["n:1"] == pre != "UNSURE"
    assert F.gate(site.bundle, site.reviewers[FIRST].session(), site.bundle.items["i07"],
                  site.records(FIRST)).returned is None


# ------------------------------------------------------------------ the same bytes as at 2bf2182


def _journey(site, app) -> tuple[list[str], list[str], list[dict], str]:  # noqa: F811
    """One reviewer on i07, from the blind form to a first assessment with a hand-changed
    judgment and a changed answer, then saved: (the pages, fragments, draft and dashboard
    before the reveal; the same of the first assessment; the stored records; the page right
    after the assessment's save)."""
    b = site.browser(app).sign_in(FIRST)
    reading, form = scenario_reading(site.bundle, "i07")
    blind = [b.open("i07").text]
    b.fill(reading)
    blind.append(b.shown.text)
    blind.append(b.post("/form/i07/state", b.shown.data(), headers=FRAGMENT).get_data(
        as_text=True))
    blind.append(json.dumps(site.sql("SELECT fields FROM draft"), sort_keys=True))
    blind.append(site.browser(app).sign_in(FIRST).open("i07").text)  # the draft, reopened
    blind.append(b.get("/").get_data(as_text=True))
    saved = b.save(confidence=form["confidence"], flags=form["flags"], notes=form["notes"])
    first = [saved.text]  # the first assessment, pre-set by the rule
    first.append(b.post("/form/i07/state", saved.data(), headers=FRAGMENT).get_data(
        as_text=True))
    first.append(b.set({"v.side": "UNSURE"}).text)
    first.append(b.set({"side": "LONG"}).text)  # a changed answer: the rule's pre-set
    first.append(b.set({"side": "SHORT"}).text)  # and back: the rule's pre-set (no assessment)
    first.append(b.set({"v.side": "UNSURE"}).text)
    first.append(b.set({"lv.n:1.exactness": "APPROXIMATE"}).text)
    first.append(b.post("/form/i07/state", b.shown.data(), headers=FRAGMENT).get_data(
        as_text=True))
    first.append(json.dumps(site.sql("SELECT fields FROM draft"), sort_keys=True))
    first.append(b.get("/").get_data(as_text=True))
    b.save(confidence="HIGH", notes="the first assessment")
    return blind, first, site.records(FIRST), b.shown.text


ONE_CLOCK = datetime(2026, 11, 25, 9, 59, 30, tzinfo=UTC)  # the one instant of both runs


def _clock(monkeypatch, instant: datetime) -> None:
    """The time every record of a run is stored with: ``A.datetime.now`` (both runs build their
    records with today's ``A.build_annotation`` and ``A.build_system_shown``; the code taken
    from ``BASE`` is the site's pages and forms only, which read the records' ``at``)."""
    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant if tz is None else instant.astimezone(tz)

    monkeypatch.setattr(A, "datetime", Fixed)


def _two_runs(tmp_path, store, dsn, monkeypatch, old_at: datetime, new_at: datetime):  # noqa: F811
    """The journey at ``BASE`` on one site and today on another, with their clocks."""
    from reviewer_web.store import AdminStore

    old_site = Site(tmp_path / "base", store, dsn)
    other = fresh_database()
    admin = AdminStore(other)
    admin.init_schema()
    new_site = Site(tmp_path / "now", admin, other)
    _clock(monkeypatch, old_at)
    old = _journey(old_site, _baseline_app().create_app(old_site.store, old_site.outbox,
                                                         old_site.config))
    _clock(monkeypatch, new_at)
    return old, _journey(new_site, None)


def test_one_clock_for_both_runs_whatever_minute_they_fall_in(tmp_path, store, dsn,  # noqa: F811
                                                              monkeypatch):
    """The comparison below once failed when its two runs fell in different minutes ("saved
    at 19:47 UTC" against "19:46 UTC"). Two runs a minute apart (09:59:59 and 10:00:00, without
    waiting): the pages differ in the saved minute and in nothing else, so the records' time is
    the only clock in them; ``test_before_the_reveal...`` runs both on ONE clock."""
    old, new = _two_runs(tmp_path, store, dsn, monkeypatch,
                         datetime(2026, 11, 25, 9, 59, 59, tzinfo=UTC),
                         datetime(2026, 11, 25, 10, 0, 0, tzinfo=UTC))
    pages = [*zip(old[0], new[0], strict=True), *zip(old[1], new[1], strict=True)]
    differing = [(a, c) for a, c in pages if _same(a) != _same(c)]
    assert differing  # the minute shows: the comparison sees it
    for a, c in differing:
        assert _same(a).replace("09:59", "HH:MM") == _same(c).replace("10:00", "HH:MM")


def test_before_the_reveal_and_a_first_assessment_are_the_same_bytes_as_before(
        tmp_path, store, dsn, monkeypatch):  # noqa: F811
    old, new = _two_runs(tmp_path, store, dsn, monkeypatch, ONE_CLOCK, ONE_CLOCK)
    assert {r["at"] for r in old[2] + new[2]} == {ONE_CLOCK.isoformat()}  # no other clock
    assert _same(new[1][0]) != _same(new[1][0].replace("</form>", "</form>.", 1))  # a byte
    for k, (a, c) in enumerate(zip(old[0], new[0], strict=True)):
        assert _same(a) == _same(c), ("before the reveal", k)
        assert "ZQSYS" not in a and W.VERDICTS["CONFIRM"] not in a
    for k, (a, c) in enumerate(zip(old[1], new[1], strict=True)):
        assert _same(a) == _same(c), ("first assessment", k)
    assert _judgment(new[1][3], "side") == ("CORRECT", True)
    assert _judgment(new[1][4], "side") == ("CONFIRM", True)  # changed back: pre-set, as before
    # The same records but for the time of storing (the store's own clock) and the chain's
    # hash of the line before, which holds that time.
    def kept(records):
        return [{k: v for k, v in r.items() if k not in ("at", "prev_sha256")} for r in records]
    assert kept(old[2]) == kept(new[2]) and [set(r) for r in old[2]] == [set(r) for r in new[2]]
    assert [r["phase"] for r in new[2]] == [A.INDEPENDENT, A.SYSTEM_SHOWN, A.AFTER_REVEAL]
    assert new[2][-1]["field_verdicts"]["side"] == "UNSURE"
    # The page right after the save is a reopened assessment: it differs from 2bf2182 exactly
    # by the judgments being the stored ones, shown as the reviewer's own (no "Pre-set" note and
    # its hidden input). Here every stored judgment the rule had not pre-set, ...
    then, now = old[3], new[3]
    assert _judgment(then, "side") == ("CONFIRM", True)  # 2bf2182: the pre-set again
    assert _judgment(now, "side") == ("UNSURE", False)  # now: what was saved
    # ... and removing the notes and the chosen judgments leaves the same page.
    def bare(text):
        text = re.sub(r'<input type="hidden" name="ui\.vp\.[^"]+" value="[A-Z_]*">'
                      r'<p class="note preset">[^<]*</p>', "", _same(text))
        return re.sub(r'(<input type="radio" name="v\.[^"]+" id="[^"]*" value="[A-Z_]+")'
                      r' checked>', r"\1>", text)
    assert bare(then) == bare(now)
