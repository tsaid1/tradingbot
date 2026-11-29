"""The futures month after the reveal (display only): each number the system read shows the
reviewer's and the system's answers cell by cell, side by side and in words ("Doesn't apply",
"The posts shown don't say", never blank); a pre-set "No, my answer is right" names the cells it
comes from; two different-looking answers the rubric counts as the same say so. Nothing of it
exists before the reveal, and nothing that is posted, pre-set, stored or scored changes: the
judgment of every row is the rubric's own (``R.prefill_row_verdict``), the inputs keep their names
and values, and the blind form is the same byte for byte whatever month the system read.
INVENTED data."""

from __future__ import annotations

import html
import itertools
import json
import re

from hosted_pg import fresh_database
from hosted_web_site import (  # noqa: F401 - fixtures
    FIRST,
    Site,
    dsn,
    scenario_reading,
    store,
)
from reviewer_web import forms as F
from reviewer_web import wording as W

from tradingbot.runtime import adjudication as A
from tradingbot.runtime import adjudication_rubric as R

FRAGMENT = {"X-Fragment": "form"}
NS, NA = R.NOT_STATED, R.NOT_APPLICABLE


def _row(role="INTENDED_ENTRY", exactness="EXACT", month=NS, named="", key="n:0") -> dict:
    return {"row": key, "role": role, "exactness": exactness, "contract_month": month,
            "month_named": named}


def _sys(role="INTENDED_ENTRY", exactness="EXACT", month=NA) -> dict:
    return {"role": role, "exactness": exactness, "contract_month": month}


def _cells(completed, sys_row) -> dict:
    pre = R.prefill_row_verdict(completed, sys_row)
    return {c["column"]: c for c in F.row_comparison(completed, sys_row, pre)}, pre


# ------------------------------------------------------------------ the words, without the site


def test_the_owners_words_are_used_as_given():
    assert W.DOESNT_APPLY == "Doesn't apply"
    assert W.POSTS_SILENT == "The posts shown don't say"
    assert W.verdict_preset_row(["contract_month"]) == (
        "Pre-set to “No, my answer is right” because your answer differs from the system's in "
        "the futures month. Compare both with the post, and change this if the system is right.")
    assert W.listed(["a", "b", "c"]) == "a, b and c" and W.listed(["a", "b"]) == "a and b"


def test_both_directions_of_the_month_and_a_matching_row_in_words():
    # The reviewer's posts don't say the month (a futures series); the system: doesn't apply.
    cells, pre = _cells(_row(month=NS), _sys(month=NA))
    assert pre == "CORRECT" and F.row_differs(_row(month=NS), _sys(month=NA)) == [
        "contract_month"]
    month = cells["contract_month"]
    assert (month["mine"], month["system"], month["differs"], month["same_note"]) == (
        W.POSTS_SILENT, W.DOESNT_APPLY, True, "")
    assert not cells["role"]["differs"] and not cells["exactness"]["differs"]
    # The other way: the month doesn't apply to the reviewer (no futures series); the system:
    # the posts don't say. The rubric counts it as the same, and the page says so.
    cells, pre = _cells(_row(month=NA), _sys(month=NS))
    month = cells["contract_month"]
    assert pre == "CONFIRM" and (month["mine"], month["system"], month["differs"]) == (
        W.DOESNT_APPLY, W.POSTS_SILENT, False)
    assert month["same_note"] == W.COUNTED_SAME_MONTH
    # The same answer on both sides: no mark, no sentence.
    cells, pre = _cells(_row(month=NS), _sys(month=NS))
    assert pre == "CONFIRM" and (cells["contract_month"]["mine"],
                                 cells["contract_month"]["system"]) == (W.POSTS_SILENT,) * 2
    assert not any(c["differs"] or c["same_note"] for c in cells.values())
    cells, pre = _cells(_row(month=NA), _sys(month=NA))
    assert pre == "CONFIRM" and cells["contract_month"]["system"] == W.DOESNT_APPLY


def test_an_empty_month_of_the_system_and_a_named_month_have_their_words():
    for mine in (NS, NA):
        cells, pre = _cells(_row(month=mine), _sys(month=""))
        month = cells["contract_month"]
        assert pre == "CONFIRM" and month["system"] == W.SYSTEM_NO_ANSWER
        assert month["same_note"] == W.COUNTED_SAME_EMPTY and not month["differs"]
    cells, pre = _cells(_row(month="NAMED", named="Z6"), _sys(month="NAMED"))
    assert pre == "CONFIRM" and cells["contract_month"]["mine"] == \
        "Yes, a month the post names: Z6"
    assert cells["contract_month"]["system"] == "Yes, a month the post names"
    # Two named months count as the same and look different (only the reviewer's shows the month
    # as typed): the sentence says that, never that neither ties the number to a month.
    assert cells["contract_month"]["same_note"] == W.COUNTED_SAME_NAMED
    assert "both say the post names a month" in W.COUNTED_SAME_NAMED
    cells, pre = _cells(_row(month="NAMED", named="Z6"), _sys(month="FRONT"))
    assert pre == "CORRECT" and cells["contract_month"]["differs"]
    assert cells["contract_month"]["system"] == "Yes, the nearest (front) month"
    # Several cells: the note names each of them, in the order of the row.
    completed, sys_row = _row(role="STOP", exactness="APPROXIMATE", month=NS), _sys(month=NA)
    assert F.row_differs(completed, sys_row) == ["role", "exactness", "contract_month"]
    assert "in what the number is, how exactly it is given and the futures month." in \
        W.verdict_preset_row(F.row_differs(completed, sys_row))


# Every row a reviewer's completed reading can hold (a price-table row of a table that applies)
# against every level a bundle can hold (``adjudication._levels``: the closed sets, or empty).
MINE = list(itertools.product(R.TABLE_ROLES, (*R.ROW_EXACTNESS, NA, ""), (*R.ROW_MONTHS, NA, "")))
SYSTEM = list(itertools.product(("", *A.PRICE_ROLES), ("", *A.EXACTNESS),
                                ("", *A.CONTRACT_MONTHS)))


def test_the_note_names_a_cell_exactly_when_the_rule_presets_a_disagreement():
    """For every reviewer row and every system level of the closed lists: the rubric's pre-set
    is "No, my answer is right" exactly when the cells named are not none; the cells marked are
    the cells named; no cell is ever blank; a cell whose two answers look different and that is
    not marked carries the sentence that they count as the same."""
    for (role, ex, month), (s_role, s_ex, s_month) in itertools.product(MINE, SYSTEM):
        completed = _row(role, ex, month, "Z6" if month == "NAMED" else "")
        sys_row = _sys(s_role, s_ex, s_month)
        pre = R.prefill_row_verdict(completed, sys_row)
        assert pre in ("CONFIRM", "CORRECT"), (completed, sys_row, pre)
        named = F.row_differs(completed, sys_row)
        assert (pre == "CORRECT") == bool(named), (completed, sys_row)
        cells = F.row_comparison(completed, sys_row, pre)
        assert [c["column"] for c in cells if c["differs"]] == (named if pre == "CORRECT"
                                                                 else [])
        for c in cells:
            assert c["mine"] and c["system"], (completed, sys_row, c)
            if c["mine"] != c["system"] and not c["differs"]:
                assert c["same_note"], (completed, sys_row, c)
            if c["same_note"]:
                assert R.same(c["column"], completed[c["column"]], sys_row[c["column"]])
            # Each sentence is true of the two answers it stands under: "neither ties this number
            # to a futures month" only where neither side holds a month; "the system gave none"
            # only where its cell is empty; "both say the post names a month" only for two NAMED.
            mine_v, theirs_v = completed[c["column"]], sys_row[c["column"]]
            if c["same_note"] == W.COUNTED_SAME_MONTH:
                assert c["column"] == "contract_month"
                assert not {mine_v, theirs_v} & {"FRONT", "NEXT", "NAMED"}, (completed, sys_row)
            if c["same_note"] == W.COUNTED_SAME_EMPTY:
                assert theirs_v == "" and mine_v not in ("FRONT", "NEXT", "NAMED")
            if c["same_note"] == W.COUNTED_SAME_NAMED:
                assert mine_v == theirs_v == "NAMED"


def test_two_answers_that_read_the_same_are_never_preset_to_disagree():
    """R4: every judgment of one question the form pre-sets. Over the closed lists of the
    reviewer's values and of the system's (``adjudication._ai``), whenever the rubric pre-sets
    "No, my answer is right", the two answers shown side by side differ in their words (the
    reviewer's as the form shows them, the system's as ``_system_words`` does; the ideas by the
    names the form gives them)."""
    families, others = ("CRUDE", "GOLD"), ("scA", "scB")
    names = {f"SEQUENCE:{s}": f"idea {s}" for s in others}
    system = {"post_label": A.POST_LABELS, "action": A.ACTIONS, "side": A.SIDES,
              "effect": A.EFFECTS, "timing": A.TIMINGS, "explicit": ("YES", "NO"),
              "entry_role": A.ENTRY_ROLES, "entry_exactness": A.EXACTNESS,
              "position_state": A.POSITION_STATES, "position_side": A.SIDES,
              "family": (*families, "OTHER", "UNKNOWN"),
              "idea": ("NEW_IDEA", "SAME_AS_PREVIOUS", "UNKNOWN", *names),
              "amendment_field": ("STOP", "TARGET", "OTHER")}
    typed = ("71.2", "71.20", "69", "75, 80", "crude", "Crude", NS, R.CANNOT_DETERMINE)
    checked = 0
    for kind in (R.INSTRUCTION, R.LABEL_ONLY):
        for f in R.compared_fields(kind):
            mine = {*R.options(f, families, others), *R.VALUE_SENTINELS.get(f, ())} - {"", NA}
            theirs = {"", *system.get(f, ())}
            if f in R.VALUE_SENTINELS or f not in system:
                mine |= set(typed) if f in R.VALUE_SENTINELS else set()
                theirs |= set(typed)
            for m, s in itertools.product(sorted(mine), sorted(theirs)):
                if R.prefill_verdict(f, m, s) != "CORRECT":
                    continue
                checked += 1
                shown_mine = names.get(m) or W.shown(f, m)
                shown_system = names.get(s) or F._system_words(f, s)
                assert shown_mine != shown_system, (kind, f, m, s, shown_mine)
    assert checked > 500


# ------------------------------------------------------------------ on the site


def _levels(item_id: str, months) -> callable:
    """An edit of the demo bundle: the system's levels of ``item_id`` get these months."""
    def edit(base):
        path = base / "bundle" / "items.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        for row in rows:
            if row["item_id"] == item_id:
                for lv, month in zip(row["ai"]["levels"], months, strict=True):
                    lv["contract_month"] = month
        path.write_text("".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n"
                                for r in rows))
        manifest = base / "bundle" / "manifest.json"
        data = json.loads(manifest.read_text())
        data["bundle_id"] = A.bundle_digest(base / "bundle")
        manifest.write_text(json.dumps(data, indent=1) + "\n")
    return edit


def _completed(site, item_id: str, reading: dict) -> dict:
    bundle = site.bundle
    item = bundle.items[item_id]
    ctx = A.form_context(bundle, item, revealed=True)
    return R.complete(A.clean_reading(reading, item, bundle), ctx)


def _judgments(shown, keys) -> dict:
    """What the page posts for the judgment of each row: (v.*, vt.*, ui.vp.*)."""
    return {k: (shown.value(f"v.row.{k}"), shown.value(f"vt.row.{k}"),
                shown.value(f"ui.vp.row.{k}")) for k in keys}


def _cell_text(shown, n: int, column: str) -> str:
    """The visible words of one cell of the comparison of row ``n`` (0-based key n:<n>)."""
    plain = shown.plain
    found = re.search(r'<div class="compare-cell[^"]*"[^>]*aria-labelledby="cmp-row-n-'
                      + str(n) + "-" + column + r'">(.*?)</dl>(.*?)</div>\s*(?=<div class="compare-cell|</div>)',
                      plain, re.DOTALL)
    assert found, (n, column)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", found.group(1) + found.group(2))).strip()


def test_after_the_reveal_the_month_of_both_directions_is_shown_and_the_preset_is_the_rules(
        tmp_path, store, dsn):  # noqa: F811
    """s16 (natural gas futures: the month is asked; the reviewer answers that the posts don't
    say) against a system that typed NOT_APPLICABLE; s01 (no futures series: the month doesn't
    apply to the reviewer) against a system that typed NOT_STATED, nothing, NOT_APPLICABLE."""
    def edit(base):
        _levels("s16a", [NA])(base)
        _levels("s01a", [NS, None, NA])(base)

    site = Site(tmp_path, store, dsn, edit=edit)
    b = site.browser().sign_in(FIRST)
    for item_id in ("s16a", "s01a"):
        reading, form = scenario_reading(site.bundle, item_id)
        b.open(item_id)
        b.fill(reading)
        assert "Saved." in b.save(confidence=form["confidence"], flags=form["flags"],
                                  notes=form["notes"]).text
    # s16a: pre-set to disagree, the note names the futures month, the cell is marked.
    shown = b.open("s16a")
    reading, _ = scenario_reading(site.bundle, "s16a")
    done = _completed(site, "s16a", reading)
    sys_rows = A.system_rows(site.bundle, site.bundle.items["s16a"])
    pre = A.prefill_row_verdicts(done[A.LEVELS], sys_rows)
    assert pre == {"n:0": "CORRECT"}
    got = _judgments(shown, ["n:0"])
    assert got["n:0"][0] == pre["n:0"] == got["n:0"][2]
    assert got["n:0"][1] == F._tag("|".join(reading[A.LEVELS][0].get(c, "") for c in R.ROW_KEYS))
    month = _cell_text(shown, 0, "contract_month")
    assert month == f"Futures month {W.CELL_DIFFERS} {W.ROW_YOURS} {W.POSTS_SILENT} " \
                    f"{W.ROW_SYSTEMS} {W.DOESNT_APPLY}", month
    assert W.verdict_preset_row(["contract_month"]) in shown.plain
    assert W.VERDICT_PRESETS["CORRECT"] not in shown.plain
    assert _cell_text(shown, 0, "role") == (f"What the number is {W.ROW_YOURS} A price to enter "
                                            f"at {W.ROW_SYSTEMS} A price to enter at")
    # s01a: the month doesn't apply to the reviewer; the system: the posts don't say (row 1),
    # nothing (row 2), doesn't apply (row 3). All pre-set to agree, by the rule.
    shown = b.open("s01a")
    reading, _ = scenario_reading(site.bundle, "s01a")
    done = _completed(site, "s01a", reading)
    keys = [r["row"] for r in done[A.LEVELS]]
    pre = A.prefill_row_verdicts(done[A.LEVELS], A.system_rows(site.bundle,
                                                               site.bundle.items["s01a"]))
    assert pre == dict.fromkeys(keys, "CONFIRM")
    assert {k: v[0] for k, v in _judgments(shown, keys).items()} == pre
    assert _cell_text(shown, 0, "contract_month") == (
        f"Futures month {W.ROW_YOURS} {W.DOESNT_APPLY} {W.ROW_SYSTEMS} {W.POSTS_SILENT} "
        f"{W.COUNTED_SAME_MONTH}")
    assert _cell_text(shown, 1, "contract_month") == (
        f"Futures month {W.ROW_YOURS} {W.DOESNT_APPLY} {W.ROW_SYSTEMS} {W.SYSTEM_NO_ANSWER} "
        f"{W.COUNTED_SAME_EMPTY}")
    assert _cell_text(shown, 2, "contract_month") == (
        f"Futures month {W.ROW_YOURS} {W.DOESNT_APPLY} {W.ROW_SYSTEMS} {W.DOESNT_APPLY}")
    assert W.CELL_DIFFERS not in shown.visible()
    # The assessment is stored as the code before stores it: the reading posted, and the
    # judgments the rubric pre-sets (nothing of the comparison).
    answers = {n: "YES" for n in R.MAPPING_FIELDS if n in shown.names}
    if answers:
        b.set(answers)
    data = dict(b.shown.data())
    done_page = b.save()
    assert "Saved." in done_page.text, done_page.visible()[:400]
    after = [r for r in site.records(FIRST) if r["phase"] == A.AFTER_REVEAL]
    assert len(after) == 1 and after[0]["item_id"] == "s01a"
    stored = after[0]
    assert stored["field_verdicts"][A.LEVELS] == pre
    assert stored["reading"] == _completed(site, "s01a", {**reading, **answers})
    assert [{c: r[c] for c in R.ROW_KEYS} for r in stored["reading"][A.LEVELS]] == [
        {c: data.get(f"lv.{k}.{c}") or NA for c in R.ROW_KEYS if c != "month_named"}
        | {"month_named": ""} for k in keys]
    assert not any(k.startswith("cmp") or "compare" in k for k in stored)
    # Reopened after the save: the same comparison, the judgment as the form pre-sets it.
    again = b.open("s01a")
    assert {k: v[0] for k, v in _judgments(again, keys).items()} == pre
    assert _cell_text(again, 0, "contract_month") == _cell_text(shown, 0, "contract_month")


def test_a_row_the_system_did_not_read_keeps_its_words(tmp_path, store, dsn):  # noqa: F811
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

    site = Site(tmp_path, store, dsn, edit=edit)
    b = site.browser().sign_in(FIRST)
    reading, form = scenario_reading(site.bundle, "s01a")
    b.open("s01a")
    b.fill(reading)
    b.save(confidence=form["confidence"], flags=form["flags"], notes=form["notes"])
    shown = b.open("s01a")
    assert F.NOT_READ_TEXT in shown.plain
    assert 'aria-labelledby="cmp-row-n-2-' not in shown.text and shown.value("v.row.n:2") is None
    assert 'aria-labelledby="cmp-row-n-1-contract_month"' in shown.text


# ------------------------------------------------------------------ blind, byte for byte


def _same(text: str, site) -> str:
    text = text.replace(site.bundle.bundle_id, "<bundle>")
    text = re.sub(r'name="_csrf" value="[0-9a-f]{64}"', 'name="_csrf" value="<csrf>"', text)
    text = re.sub(r"\b\d{1,2} [A-Z][a-z]{2} \d{4} at \d{2}:\d{2} UTC", "<when>", text)
    text = re.sub(r"\b\d{4}-\d{2}-\d{2}( at |T)\d{2}:\d{2}", "<when>", text)
    text = re.sub(r"\b\d{2}:\d{2} UTC", "<when>", text)
    return re.sub(r'name="_key" value="[^"]+"', 'name="_key" value="<key>"', text)


def _blind(site) -> list[str]:
    b = site.browser().sign_in(FIRST)
    reading, _form = scenario_reading(site.bundle, "s16a")
    seen = [b.open("s16a").text]
    b.fill(reading)
    seen.append(b.shown.text)
    fragment = b.post("/form/s16a/state", b.shown.data(), headers=FRAGMENT)
    assert fragment.headers.get("X-Fragment") == "form"
    seen.append(fragment.get_data(as_text=True))
    seen.append(json.dumps(site.sql("SELECT fields FROM draft"), sort_keys=True))
    seen.append(site.browser().sign_in(FIRST).open("s16a").text)  # the kept draft, reopened
    seen.append(b.get("/").get_data(as_text=True))
    return seen


def test_the_blind_form_is_the_same_whatever_month_the_system_read(tmp_path, store, dsn):  # noqa: F811
    """Two databases whose bundles differ only in the month of the system's level of s16a
    (NOT_APPLICABLE against FRONT): the blind page, its fragment, the kept draft (as stored and
    reopened) and the dashboard are the same bytes."""
    from reviewer_web.store import AdminStore

    sites = [Site(tmp_path / "na", store, dsn, edit=_levels("s16a", [NA]))]
    other = fresh_database()
    admin = AdminStore(other)
    admin.init_schema()
    sites.append(Site(tmp_path / "front", admin, other, edit=_levels("s16a", ["FRONT"])))
    assert sites[0].bundle.bundle_id != sites[1].bundle.bundle_id
    one, two = ([_same(t, s) for t in _blind(s)] for s in sites)
    for k, (a, c) in enumerate(zip(one, two, strict=True)):
        assert a == c, k
        for word in (W.ROW_COMPARE_HEAD, W.DOESNT_APPLY, W.CELL_DIFFERS, "compare-cell"):
            assert word not in html.unescape(a), (k, word)
