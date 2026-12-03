"""The NARROW HOLD-on-ambiguity interpreter candidate: openings and additions only (invented text only).

Switch: ``TklInterpreter(hold_possibly_not_own_entries=...)``, carried by ``[interpreter]
hold_possibly_not_own_entries`` of the runtime configuration (default false). There is no switch that
holds an exit: the broad candidate's key ``hold_possibly_not_own_actions`` is refused by the strict
configuration model.
* OFF: every reading of every case of fixtures/interpreter_hold/cases.json is the one recorded from
  aa7a902; a sample of cases, of the reviewer's fresh posts and of the sequences gives exactly the
  recorded aa7a902 runtime records (TRADINGBOT_HOLD_FULL=1 runs every case and every fresh job). The
  whole case list is also checked by scripts/compare_interpreter_hold.py --identity-commit aa7a902.
  EXCEPT the cases and fresh jobs the negated-close fix changes (NEGATED EXITS in tkl_interpreter.py: a
  negated exit is no instruction, a real verb beside it is read, an unclear negation is held): their new
  records are fixtures/interpreter_hold/negated_exit_changes.json, and with that rule switched off
  (tests/_negated_exit_rule.py) every case reads, and every changed record runs, exactly as aa7a902.
* ON: every reading is the baseline's, at most with POSSIBLY_NOT_OWN_ACTION added, and only on a
  reading whose underlying action is OPEN or ADD; the gateway HOLDs such an action with
  SOURCE_AMBIGUITIES; exits, reductions and stop changes are untouched; the counts and traces are pinned.
No network, no real broker: SimBroker on temporary files.
"""

from __future__ import annotations

import copy
import json
import os
import re
from collections import Counter
from pathlib import Path

import pytest
from _negated_exit_rule import negated_exit_rule_off

from tradingbot import interpreter_hold_eval as ev
from tradingbot.models import Action
from tradingbot.runtime.config import InterpreterConfig, parse_config
from tradingbot.tkl_interpreter import NEGATION_UNCLEAR, POSSIBLY_NOT_OWN_ACTION, TklInterpreter

DATA = Path(__file__).resolve().parents[1] / "fixtures" / "interpreter_hold"
CASES = ev.load_cases(DATA / "cases.json")
RESULTS = {r["id"]: r for r in json.loads((DATA / "results.json").read_text())["results"]}   # aa7a902
FRESH_JOBS = json.loads((DATA / "fresh_jobs.json").read_text())["jobs"]
FRESH = json.loads((DATA / "fresh_results.json").read_text())   # aa7a902
# The records the negated-close fix changes (and only those); EXPECTED / FRESH_EXPECTED: aa7a902's record,
# or the fix's record where it changes it.
NEGATED = json.loads((DATA / "negated_exit_changes.json").read_text())
EXPECTED = {cid: {**r, **{k: NEGATED["cases"][cid][k] for k in ("baseline", "candidate")}} if cid in NEGATED["cases"]
            else r for cid, r in RESULTS.items()}
FRESH_EXPECTED = {run: {jid: NEGATED["fresh"][jid][run] if jid in NEGATED["fresh"] else rec
                        for jid, rec in FRESH[run].items()} for run in ("base", "on")}
BY_TEXT = {r["text"]: r for r in EXPECTED.values()}
FULL = bool(os.environ.get("TRADINGBOT_HOLD_FULL"))
ENTRY_ACTIONS = {Action.OPEN, Action.ADD}


def _read(case: dict, *, hold: bool):
    it = TklInterpreter(hold_possibly_not_own_entries=hold)
    opener = ev.OPENERS.get(case["context"])
    posts = [ev._post(str(9000 + i), ev.CASE_OFFSET * i, t)
             for i, t in enumerate(([opener] if opener else []) + [case["text"]])]
    for p in posts[:-1]:
        it.ingest(p)
    return it.interpret(posts[-1]).classifications


def _strings(classifications) -> list[str]:
    return [f"{c.message_class.value}/{c.underlying.value}" + (f" [{', '.join(c.ambiguities)}]" if c.ambiguities else "")
            for c in classifications]


def _same_plus_at_most_the_code_on_entries(off, on) -> None:
    assert len(off) == len(on)
    for a, b in zip(off, on, strict=True):
        assert a.model_dump(exclude={"ambiguities"}) == b.model_dump(exclude={"ambiguities"})
        assert [x for x in b.ambiguities if x != POSSIBLY_NOT_OWN_ACTION] == a.ambiguities
        assert b.ambiguities.count(POSSIBLY_NOT_OWN_ACTION) <= 1
        if POSSIBLY_NOT_OWN_ACTION in b.ambiguities:   # never on an exit, a reduction or a stop change
            assert b.underlying in ENTRY_ACTIONS, (b.message_class, b.underlying, b.clause)


# ----------------------------------------------------------------------------- the switch

def test_the_switch_is_off_by_default():
    assert TklInterpreter().hold_possibly_not_own_entries is False
    assert InterpreterConfig().hold_possibly_not_own_entries is False
    assert not hasattr(TklInterpreter(), "hold_possibly_not_own")


def test_no_configuration_holds_exits_the_broad_key_is_refused(tmp_path, monkeypatch):
    with pytest.raises(ValueError):
        InterpreterConfig(hold_possibly_not_own_actions=True)

    def with_broad_key(raw, base):
        return parse_config({**raw, "interpreter": {"hold_possibly_not_own_actions": True}}, base=base)
    monkeypatch.setattr(ev, "parse_config", with_broad_key)
    with pytest.raises(ValueError, match="hold_possibly_not_own_actions"):
        ev._Run(tmp_path, [ev.OPENERS["long"]], hold=False, qoil=False)   # a valid configuration + the key


def test_the_runtime_configuration_carries_the_switch_to_the_interpreter(tmp_path):
    for hold in (False, True):
        folder = tmp_path / str(hold)
        folder.mkdir()
        run = ev._Run(folder, [ev.OPENERS["long"]], hold=hold, qoil=False)
        try:
            assert run.config.interpreter.hold_possibly_not_own_entries is hold
            assert run.service.interpreter.hold_possibly_not_own_entries is hold
        finally:
            run.close()


def test_the_case_list_and_the_fresh_posts_are_complete():
    assert len(CASES) == len(RESULTS) == 561
    assert {c["class"] for c in CASES} == {"NOT_OWN", "GENUINE", "OTHER", "DISPUTED"}
    assert len({c["text"] for c in CASES}) == len(CASES)
    sets = Counter(j["set"] for j in FRESH_JOBS)
    assert sets == {"two_action": 88, "not_own": 52, "sequence": 17, "trace": 10, "entries_sequence": 10}
    assert set(FRESH["base"]) == set(FRESH["on"]) == {j["id"] for j in FRESH_JOBS}


# ----------------------------------------------------------------------------- readings

@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_off_reads_every_case_as_aa7a902_except_the_negated_exits(case):
    assert _strings(_read(case, hold=False)) == EXPECTED[case["id"]]["baseline"]["reading"]


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_on_adds_at_most_the_one_code_and_only_to_openings_and_additions(case):
    off, on = _read(case, hold=False), _read(case, hold=True)
    _same_plus_at_most_the_code_on_entries(off, on)
    assert _strings(on) == EXPECTED[case["id"]]["candidate"]["reading"]


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_with_the_negated_exit_rule_off_every_case_reads_exactly_as_aa7a902(case):
    with negated_exit_rule_off():
        assert _strings(_read(case, hold=False)) == RESULTS[case["id"]]["baseline"]["reading"]
        assert _strings(_read(case, hold=True)) == RESULTS[case["id"]]["candidate"]["reading"]


# Every case whose record the negated-close fix changes (68 of 561). Each holds a negated exit of the
# publisher's position, now no instruction; a real verb beside a negated exit, now read alone (c539, c541,
# c542, c543, c544, c545); or an unclear negation, now held (the double negations c532, c536, c567, and the
# sentence rule's partners).
PINNED_NEGATED_CASES = [
    "c001", "c002", "c003", "c004", "c005", "c006", "c007", "c008", "c009", "c010", "c011", "c035", "c036", "c038",
    "c039", "c041", "c042", "c044", "c046", "c120", "c126", "c127", "c165", "c168", "c170", "c312", "c314", "c315",
    "c316", "c318", "c319", "c320", "c321", "c323", "c356", "c357", "c359", "c371", "c377", "c378", "c417", "c418",
    "c420", "c424", "c425", "c431", "c434", "c473", "c483", "c486", "c498", "c528", "c532", "c534", "c536", "c537",
    "c539", "c541", "c542", "c543", "c544", "c545", "c546", "c547", "c548", "c549", "c551", "c567"]
NEGATOR = re.compile(r"\b(?:not|never|no|neither|nor|cannot|without|rather than|instead of|far from)\b|n't",
                     re.IGNORECASE)


def test_the_records_the_negated_exit_rule_changes_are_pinned_and_each_holds_a_negation():
    assert sorted(NEGATED["cases"]) == PINNED_NEGATED_CASES
    assert sorted(NEGATED["fresh"]) == PINNED_NEGATED_FRESH
    for cid, change in NEGATED["cases"].items():
        assert change["text"] == RESULTS[cid]["text"] and NEGATOR.search(change["text"]), cid
        assert change["aa7a902_reading"] == RESULTS[cid]["baseline"]["reading"]
        assert (change["baseline"], change["candidate"]) != (RESULTS[cid]["baseline"], RESULTS[cid]["candidate"])
    for jid in NEGATED["fresh"]:
        texts = [p["text"] if isinstance(p, dict) else p for p in _JOB[jid]["posts"]]
        assert any(NEGATOR.search(t) for t in texts), jid


@pytest.mark.parametrize("case_id", sorted(NEGATED["cases"]))
def test_a_changed_case_runs_exactly_as_aa7a902_with_the_negated_exit_rule_off(case_id):
    case = _CASE[case_id]
    with negated_exit_rule_off():
        assert ev.run_case(case, hold=False) == RESULTS[case_id]["baseline"]
        assert ev.run_case(case, hold=True) == RESULTS[case_id]["candidate"]


@pytest.mark.parametrize("job_id", sorted(NEGATED["fresh"]))
def test_a_changed_fresh_job_runs_exactly_as_aa7a902_with_the_negated_exit_rule_off(job_id):
    with negated_exit_rule_off():
        assert _json(ev.run_sequence(_JOB[job_id], hold=False)) == FRESH["base"][job_id]
        assert _json(ev.run_sequence(_JOB[job_id], hold=True)) == FRESH["on"][job_id]


@pytest.mark.parametrize("job", FRESH_JOBS, ids=[j["id"] for j in FRESH_JOBS])
def test_fresh_posts_on_adds_at_most_the_code_and_only_to_openings_and_additions(job):
    """The reviewer's fresh posts and sequences, read post by post (the interpreter's memory advancing
    as in the runtime). Before the V2 memory rule the readings ON equal OFF plus the code; with it, a
    later post may differ only where an earlier held opening left no idea (checked in the runtime
    records below), so here each post is read on the OFF memory."""
    opener = ev.OPENERS.get(job["context"])
    texts = ([opener] if opener else []) + [p["text"] if isinstance(p, dict) else p for p in job["posts"]]
    off_it = TklInterpreter()
    for i, t in enumerate(texts):
        post = ev._post(str(9000 + i), ev.CASE_OFFSET * i, t)
        on_it = TklInterpreter(context=copy.deepcopy(off_it.context), hold_possibly_not_own_entries=True)
        on = on_it.interpret(post).classifications
        off = off_it.interpret(post)
        _same_plus_at_most_the_code_on_entries(off.classifications, on)
        off_it.observe(post, off)


def test_exits_are_never_held_by_the_switch():
    """The broad candidate's harmful holds: a negated close, a genuine close named after a listed noun,
    a question-form report, a market clause beside the publisher's own exit, c543 (first verb an exit)."""
    for text in ("$TLT: We are not closing this position.", "$TLT: Closing the rate trade here.",
                 "$TLT: Have we closed the long? Yes, at $94.00.", "$TLT: Not trimming but adding to the long at $89.00.",
                 "$TLT: Taking profits on half here, the market is closing higher today.",
                 "$TLT: We are not closing, raising our stop to $87.00.", "$TLT: Dealers are raising the stop to $87.00."):
        case = {"context": "long", "text": text}
        on, off = _read(case, hold=True), _read(case, hold=False)
        assert [c.model_dump() for c in on] == [c.model_dump() for c in off], text   # the cue is internal
        assert ev.run_case(case, hold=True) == ev.run_case(case, hold=False), text  # and changes nothing


def test_negated_infinitive_and_past_forms_of_an_addition_get_the_code():
    for text, cls in (("$TLT: We do not plan to add to the long.", "CONDITIONAL"),
                      ("$TLT: We have not added to the long at $88.50.", "RETROSPECTIVE"),
                      ("$TLT: We are not adding to our long at $88.50.", "ADD")):
        (c,) = _read({"context": "long", "text": text}, hold=True)
        assert (c.message_class.value, c.underlying) == (cls, Action.ADD) and POSSIBLY_NOT_OWN_ACTION in c.ambiguities


# ----------------------------------------------------------------------------- runtime records

_SAMPLE_IDS = sorted({r["id"] for r in RESULTS.values() if r["buckets"] and r["buckets"][0] in (
    "wrong_prevented", "wrong_introduced", "genuine_newly_held", "genuine_lost")}
    | {next(r["id"] for r in RESULTS.values() if r["context"] == ctx) for ctx in ev.OPENERS}
    | {"c001", "c002", "c003", "c013", "c543"})
RUNTIME_IDS = [c["id"] for c in CASES] if FULL else _SAMPLE_IDS
_CASE = {c["id"]: c for c in CASES}


@pytest.mark.parametrize("case_id", RUNTIME_IDS)
def test_runtime_records_off_and_on_are_the_recorded_ones(case_id):
    case = _CASE[case_id]
    assert ev.run_case(case, hold=False) == EXPECTED[case_id]["baseline"]
    assert ev.run_case(case, hold=True) == EXPECTED[case_id]["candidate"]


def _differs(job_id: str) -> bool:
    return FRESH["base"][job_id] != FRESH["on"][job_id]


_FRESH_SAMPLE = sorted({j["id"] for j in FRESH_JOBS if _differs(j["id"])} | {"I06", "N03", "S01a_rate_trade_then_reopen"})
FRESH_IDS = [j["id"] for j in FRESH_JOBS] if FULL else _FRESH_SAMPLE
_JOB = {j["id"]: j for j in FRESH_JOBS}


def _json(x):
    return json.loads(json.dumps(x))


@pytest.mark.parametrize("job_id", FRESH_IDS)
def test_fresh_and_sequence_records_off_equal_aa7a902_and_on_the_recorded_ones(job_id):
    """Recorded by the reviewer's harness (copied, symbol and limit changes added) on aa7a902's own src
    (base) and on this branch with the switch on; every post: reading, action rows, new orders with child
    legs, stop and limit changes, position, protective stops, the interpreter's idea context."""
    job = _JOB[job_id]
    assert _json(ev.run_sequence(job, hold=False)) == FRESH_EXPECTED["base"][job_id]
    assert _json(ev.run_sequence(job, hold=True)) == FRESH_EXPECTED["on"][job_id]


# ----------------------------------------------------------------------------- the gateway's hold

def test_a_detected_entry_is_held_with_the_existing_ambiguity_reason_and_an_exit_is_not():
    add = {"context": "long", "text": "$TLT: We are not adding to our long at $88.50."}
    off, on = ev.run_case(add, hold=False), ev.run_case(add, hold=True)
    assert off["orders"] == ["BUY 2 LMT @88.50"] and off["position_after"] == ["TLT +4"]   # today: doubles
    assert on["orders"] == [] and on["position_after"] == ["TLT +2"] and on["stop_after"] == ["TLT SELL 2 STOP 86.00"]
    assert on["actions"] == [{"action": "ADD", "status": "HOLD",
                              "reasons": ["SOURCE_AMBIGUITIES", POSSIBLY_NOT_OWN_ACTION]}]
    close = {"context": "long", "text": "$TLT: We are not closing this position."}
    assert ev.run_case(close, hold=True) == ev.run_case(close, hold=False)   # exits: exactly as today


def test_the_held_entry_is_an_operator_exception(tmp_path):
    run = ev._Run(tmp_path, [ev.OPENERS["long"], "$TLT: We are not adding to our long at $88.50."], hold=True,
                  qoil=False)
    try:
        run.run_until(ev.CASE_OFFSET + 60)
        exceptions = [e for e in run.store.exceptions(open_only=True) if e["source_id"] == run.posts[1].source_id]
        assert [(e["kind"], e["reasons"]) for e in exceptions] == [
            ("SIGNAL_HOLD", ["SOURCE_AMBIGUITIES", POSSIBLY_NOT_OWN_ACTION])]
    finally:
        run.close()


# ----------------------------------------------------------------------------- pinned counts and traces

def test_the_counts_on_the_case_list():
    buckets = Counter(b for r in RESULTS.values() for b in r["buckets"])
    assert {k: buckets.get(k, 0) for k in ev.DEFINITIONS} == {
        "wrong_prevented": 4, "wrong_remaining": 114, "wrong_introduced": 3, "genuine_newly_held": 1, "genuine_lost": 0, "genuine_executed_both": 259, "held_both": 92, "no_trade_both": 72}
    # G: GENUINE exits that aa7a902 itself holds through a group with a negated addition now execute
    # alone (the author's definition counts them as "introduced"; each is the publisher's own exit).
    assert sorted(r["id"] for r in RESULTS.values() if "wrong_introduced" in r["buckets"]) == ['c115', 'c332', 'c422']
    assert all(_CASE[i]["class"] == "GENUINE" for i in ('c115', 'c332', 'c422'))
    assert sorted(r["id"] for r in RESULTS.values() if "wrong_prevented" in r["buckets"]) == [
        "c012", "c362", "c374", "c550"]
    assert [r["id"] for r in RESULTS.values() if "genuine_newly_held" in r["buckets"]] == ["c554"]
    for r in RESULTS.values():   # the buckets follow from the records
        assert r["buckets"] == ev.classify(_CASE[r["id"]], r["baseline"], r["candidate"])


def test_the_fresh_posts_whose_runtime_record_changes():
    changed = sorted(j for j in FRESH["base"] if _differs(j))
    assert changed == PINNED_FRESH_CHANGED


# Every fresh job whose record the negated-close fix changes (49 of 177): each holds a negated exit.
PINNED_NEGATED_FRESH = [
    "I01", "I04", "I05", "I06", "I10", "I11", "I20", "I21", "I22", "I37", "I44", "I45", "I46", "I48", "I49", "I50",
    "I51", "I61", "I63", "I64", "I66", "N27", "S03a_double_neg_then", "S05b_negclose_then_close",
    "S09d_negclose_then_followups", "S12_trace3_then", "S17_held_close_then_reopen_then_stop",
    "T1alt_named_by_earlier_work", "T3", "T3_order_reversed", "W01", "W02", "W05", "W06", "W07", "W08", "W09", "W13",
    "W14", "W15", "W16", "W17", "W19", "W20", "W21", "W22", "W23", "W24", "W25"]

PINNED_FRESH_CHANGED = [   # every fresh job whose record (any post: actions, orders, book, memory) changes
    "E01_genuine_flagged_then_followups", "E02_genuine_flagged_then_restatement", "E03_genuine_flagged_then_reannouncement", "E04_desk_flagged_then_reannouncement_add_close", "E05_question_answer_flagged_then_add_close", "E06_object_flagged_then_stop_reannouncement_close", "E07_short_genuine_flagged_then_cover", "E08_negated_open_then_open_add_stop_close", "E09_actor_open_then_open_close", "E10_negated_open_then_restatement", "I17", "I18", "I19", "I54", "I56", "I58", "I60", "I65", "I69", "N21", "N38", "N44", "S07c_negadd_then_add", "S08c_short_negadd_then_add", "S11_negopen_then_open", "T1_at_8850", "T1_stated_87", "T1alt_negated_opening", "T1alt_same_price"]


def test_trace_negated_addition_is_held():
    case = {"context": "long", "text": "$TLT: We are not adding to our long at $87.00."}
    off, on = ev.run_case(case, hold=False, market="87.00"), ev.run_case(case, hold=True, market="87.00")
    assert off["orders"] == ["BUY 2 LMT @87.00"] and off["position_after"] == ["TLT +4"]
    assert off["stop_after"] == ["TLT SELL 4 STOP 86.00"]
    assert on["orders"] == [] and on["position_after"] == ["TLT +2"] and on["stop_after"] == ["TLT SELL 2 STOP 86.00"]
    assert on["actions"] == [{"action": "ADD", "status": "HOLD",
                              "reasons": ["SOURCE_AMBIGUITIES", POSSIBLY_NOT_OWN_ACTION]}]


def test_trace_genuine_addition_and_close_execute_in_both():
    add = {"context": "long", "text": "$TLT: Adding to our long at $87.40, no change to the stop."}
    off, on = ev.run_case(add, hold=False, market="87.40"), ev.run_case(add, hold=True, market="87.40")
    assert off == on and on["orders"] == ["BUY 2 LMT @87.40"] and on["position_after"] == ["TLT +4"]
    close = {"context": "long", "text": "$TLT: We are closing this position here."}
    off, on = ev.run_case(close, hold=False), ev.run_case(close, hold=True)
    assert off == on and on["position_after"] == [] and on["stop_after"] == []


def test_trace_mixed_post_is_the_same_on_and_off():
    """The negated close with a stop change: the narrow rule does not touch it. On aa7a902 nothing was
    released on either run (the false CLOSE and the MODIFY failed together); since the negated-close fix
    the close is no instruction and the stop change executes alone, on both runs."""
    r = BY_TEXT["$TLT: We are not closing, raising our stop to $87.00."]
    assert r["baseline"] == r["candidate"]
    assert r["candidate"]["orders"] == ["STOP 86.00 -> 87.00"]   # the amendment only; nothing sold
    assert r["candidate"]["position_after"] == ["TLT +2"] and r["candidate"]["stop_after"] == ["TLT SELL 2 STOP 87.00"]
    old = RESULTS[r["id"]]["candidate"]
    assert old["orders"] == [] and old["stop_after"] == ["TLT SELL 2 STOP 86.00"]   # aa7a902


# ----------------------------------------------------------------------------- V2: no idea from a held opening

NEGATED_OPENING = "$TLT: We are not going long at $88.50. Stop: $86.00. Target: $95.00."


def test_v2_a_held_opening_does_not_become_an_idea_in_the_interpreters_memory():
    for hold, ideas in ((False, 1), (True, 0)):
        it = TklInterpreter(hold_possibly_not_own_entries=hold)
        it.ingest(ev._post("9000", 0, NEGATED_OPENING))
        assert len(it.context.ideas) == ideas
    it = TklInterpreter(hold_possibly_not_own_entries=True)   # an opening without the code: an idea as today
    it.ingest(ev._post("9000", 0, ev.OPENERS["long"]))
    assert len(it.context.ideas) == 1


def test_v2_the_memory_rule_needs_the_switch():
    """Off, a reading that carried the code from elsewhere (constructed here) still opens an idea."""
    it = TklInterpreter(hold_possibly_not_own_entries=True)
    post = ev._post("9000", 0, NEGATED_OPENING)
    interpreted = it.interpret(post)
    assert POSSIBLY_NOT_OWN_ACTION in interpreted.classifications[0].ambiguities
    off = TklInterpreter()
    off.observe(post, interpreted)
    assert len(off.context.ideas) == 1


def _positions(job_id: str, run: str) -> list[list[str]]:
    return [s["position"] for s in FRESH[run][job_id]["steps"]]


def test_v2_s11_the_genuine_opening_after_a_held_negated_opening_is_followed():
    job = "S11_negopen_then_open"
    assert _positions(job, "base") == [["TLT +2"], ["TLT +2"], ["TLT +2"], ["TLT +2"]]   # aa7a902: long by accident
    assert _positions(job, "on") == [[], ["TLT +2"], ["TLT +4"], []]                     # = the publisher
    first = FRESH["on"][job]["steps"][0]
    assert first["orders"] == [] and first["ctx_ideas"] == {}


def test_v2_cost_a_genuine_opening_the_detection_flags():
    """E03: the flagged genuine opening is held (follower flat while the publisher is long); its
    re-announcement is then followed (no duplicate idea), so the follower enters late; the close follows.
    On aa7a902 the re-announcement is a second idea, and the close is held (two open ideas)."""
    job = "E03_genuine_flagged_then_reannouncement"
    assert _positions(job, "base") == [["TLT +2"], ["TLT +2"], ["TLT +2"]]
    assert _positions(job, "on") == [[], ["TLT +2"], []]


# ----------------------------------------------------------------------------- G: the group rule

def _last(job_id: str, context: str, text: str, *, hold: bool) -> dict:
    return _json(ev.run_sequence({"id": job_id, "context": context, "posts": [text]}, hold=hold))["steps"][-1]


def _statuses(step: dict) -> list[tuple[str, str]]:
    return [(a["action"], a["status"]) for a in step["actions"]]


@pytest.mark.parametrize("context, text, base_rel, on_rel, on_pos, on_stops", [
    # D05: a third party's addition beside the publisher's own close (review A5)
    ("long", "$TLT: Dealers are adding to longs at $88.50 and we are closing ours.",
     ["TLT BUY 2 LMT @88.50", "TLT SELL 4 LMT @87.62 RO"], ["TLT SELL 2 LMT @87.62 RO"], [], []),
    # D14: the short mirror
    ("short", "$TLT: Dealers are adding to shorts at $88.50 and we are covering ours.",
     ["TLT BUY 4 LMT @89.38 RO", "TLT SELL 2 LMT @88.50"], ["TLT BUY 2 LMT @89.38 RO"], [], []),
    # D02: a third party's addition beside the publisher's own stop change
    ("long", "$TLT: Funds are adding to longs at $88.50 and we are raising our stop to $87.00.",
     ["STOP TLT 86.00->87.00", "TLT BUY 2 LMT @88.50"], ["STOP TLT 86.00->87.00"], ["TLT +2"], ["TLT SELL 2 STOP 87.00"]),
    # D01: a negated addition beside the publisher's own reduction
    ("long", "$TLT: We are not adding to the long at $88.50, and we are trimming half here.",
     ["TLT BUY 2 LMT @88.50", "TLT SELL 2 LMT @87.62 RO"], ["TLT SELL 1 LMT @87.62 RO"], ["TLT +1"],
     ["TLT SELL 1 STOP 86.00"]),
    # H01: a GENUINE addition the detection flags, beside a genuine stop change: the addition is newly
    # held (the cost of the detection), the stop change is no longer held with it
    ("long", "$TLT: We cannot not be adding here at $88.50, and we are raising the stop to $87.00.",
     ["STOP TLT 86.00->87.00", "TLT BUY 2 LMT @88.50"], ["STOP TLT 86.00->87.00"], ["TLT +2"], ["TLT SELL 2 STOP 87.00"]),
])
def test_g_a_held_entry_no_longer_fails_the_publishers_own_instruction(context, text, base_rel, on_rel, on_pos, on_stops):
    off, on = _last("g", context, text, hold=False), _last("g", context, text, hold=True)
    assert sorted(off["orders"] + off["stop_changes"]) == base_rel           # aa7a902: the group executes
    assert sorted(on["orders"] + on["stop_changes"]) == on_rel
    assert on["position"] == on_pos and on["stops"] == on_stops
    held = [a for a in on["actions"] if a["status"] == "HOLD"]
    assert len(held) == 1 and held[0]["action"] in ("ADD", "OPEN")
    assert held[0]["reasons"] == ["SOURCE_AMBIGUITIES", POSSIBLY_NOT_OWN_ACTION]   # held alone, not as a group
    assert all(a["status"] == "EXECUTED" for a in on["actions"] if a["action"] not in ("ADD", "OPEN"))


def test_g_a_close_main_itself_group_holds_now_executes():
    """Review NOTE 8 / A01: on aa7a902 the genuine close and the negated reversal fail together
    (OPPOSITE_IDEA_IN_SAME_CONTRACT); with G the negated opening is held alone and the close executes."""
    text = "$TLT: Closing the long at $88.50 and we are not going short."
    off, on = _last("a01", "long", text, hold=False), _last("a01", "long", text, hold=True)
    assert off["orders"] == [] and off["position"] == ["TLT +2"]
    assert on["orders"] == ["TLT SELL 2 LMT @87.62 RO"] and on["position"] == []
    assert _statuses(on) == [("CLOSE", "EXECUTED"), ("OPEN", "HOLD")]


@pytest.mark.parametrize("text", [
    "$TLT: We are not adding to the long at $88.50, and we are not exiting this position here.",
    "$TLT: We are not exiting this position here, and we are not adding to the long at $88.50.",
    "$TLT: We are not adding to the long at $88.50, and we are not trimming half here.",
])
def test_g_a_negated_exit_beside_a_held_entry_executes_nothing(text):
    """The rule's known price below was paid by these three on aa7a902 (the negated exit, decided as if the
    held entry were not there, sold). Since the negated-close fix the negated exit is no instruction, and
    the negated addition is held by the detection and by the negated-exit sentence rule."""
    on = _last("u", "long", text, hold=True)
    assert on["orders"] == [] and on["stop_changes"] == [] and on["position"] == ["TLT +2"]
    assert sorted((a["action"], a["status"], tuple(a["reasons"])) for a in on["actions"]) == [
        ("ADD", "HOLD", ("SOURCE_AMBIGUITIES", POSSIBLY_NOT_OWN_ACTION, NEGATION_UNCLEAR)),
        ("NO_TRADE", "NO_TRADE", ("COMMENTARY_OR_SUMMARY",))]


@pytest.mark.parametrize("text, on_rel, on_pos, price", [
    # The rule's KNOWN PRICE: a doubtful exit beside a held entry is decided as if the entry clause were
    # not there. A third party's close then executes where today's grouping happened to hold it (or traded
    # it together with the wrong addition). Each only reduces exposure. (A NEGATED close or reduction no
    # longer pays it: test_g_a_negated_exit_beside_a_held_entry_executes_nothing.)
    ("$TLT: Funds are closing longs, adding to ours at $88.50.",            # the carried actor flags ours
     ["TLT SELL 2 LMT @87.62 RO"], [], True),
    # A genuine exit the detection doubts ("rate trade", "rates") executes: right for a follower.
    ("$TLT: We are not adding to the long at $88.50, and we are closing the rate trade here.",
     ["TLT SELL 2 LMT @87.62 RO"], [], False),
    ("$TLT: Dealers are adding to longs at $88.50, and we are trimming rates by half here.",
     ["TLT SELL 1 LMT @87.62 RO"], ["TLT +1"], False),
    # Three members: the two exits stay grouped among themselves and execute; only the entry is held.
    ("$TLT: Funds are adding to longs at $88.50, we are selling half here and funds are closing longs.",
     ["TLT SELL 1 LMT @87.62 RO", "TLT SELL 1 LMT @87.62 RO"], [], True),
])
def test_g_unconditional_a_held_entry_never_holds_another_member(text, on_rel, on_pos, price):
    on = _last("u", "long", text, hold=True)
    assert sorted(on["orders"] + on["stop_changes"]) == on_rel and on["position"] == on_pos
    held = [a for a in on["actions"] if a["status"] == "HOLD"]
    assert len(held) == 1 and held[0]["action"] in ("ADD", "OPEN")
    assert held[0]["reasons"] == ["SOURCE_AMBIGUITIES", POSSIBLY_NOT_OWN_ACTION]
    assert all(a["status"] == "EXECUTED" for a in on["actions"] if a["action"] not in ("ADD", "OPEN"))
    assert all("ATOMIC_GROUP_REJECTED" not in a["reasons"] for a in on["actions"])
    del price   # True: a doubtful exit released (the known price); False: a genuine exit released


def test_g_three_members_the_remaining_two_stay_one_group():
    from tradingbot.tkl_interpreter import group_linked_actions
    text = "$TLT: Funds are adding to longs at $88.50, we are selling half here and funds are closing longs."
    it = TklInterpreter(hold_possibly_not_own_entries=True)
    it.ingest(ev._post("9000", 0, ev.OPENERS["long"]))
    actions = group_linked_actions(it.interpret(ev._post("9001", 60, text))).actions
    assert [(a.action.value, a.atomic_group) for a in actions] == [("ADD", None), ("REDUCE", "s0-TLT"),
                                                                   ("CLOSE", "s0-TLT")]


def test_g_group_rule_is_inert_without_the_switch():
    from tradingbot.tkl_interpreter import group_linked_actions
    text = "$TLT: Dealers are adding to longs at $88.50 and we are closing ours."
    for hold, groups in ((False, {"s0-TLT"}), (True, {None})):
        it = TklInterpreter(hold_possibly_not_own_entries=hold)
        it.ingest(ev._post("9000", 0, ev.OPENERS["long"]))
        interpreted = it.interpret(ev._post("9001", 60, text))
        assert {a.atomic_group for a in group_linked_actions(interpreted).actions} == groups


def test_the_carried_actor_is_reset_between_posts():
    """A third-party subject detected in sentence 0 of one post must not flag the subject-less sentence 0
    of the next post; inside one sentence it does."""
    it = TklInterpreter(hold_possibly_not_own_entries=True)
    it.ingest(ev._post("9000", 0, ev.OPENERS["long"]))
    same = it.interpret(ev._post("9001", 60, "$TLT: Funds are closing longs and adding to longs at $88.50."))
    assert [POSSIBLY_NOT_OWN_ACTION in c.ambiguities for c in same.classifications] == [False, True]
    it.ingest(ev._post("9002", 120, "$TLT: Funds are closing longs."))
    second = it.interpret(ev._post("9003", 180, "$TLT: Adding to our long at $88.50."))
    assert [POSSIBLY_NOT_OWN_ACTION in c.ambiguities for c in second.classifications] == [False]


def test_v2_a_stated_position_with_the_code_still_records_the_idea():
    """Review SHOULD FIX 3: the V2 skip is for CURRENT openings only. A stated position the detection
    misfires on ("rates" object rule) is reconciled, never held, so the publisher's idea is recorded."""
    text = "We bought rates via $TLT at $88.50 last week."
    for hold in (False, True):
        it = TklInterpreter(hold_possibly_not_own_entries=hold)
        interpreted = it.ingest(ev._post("9000", 0, text))
        (c,) = interpreted.classifications
        assert (c.message_class.value, c.underlying) == ("RETROSPECTIVE", Action.OPEN)
        assert (POSSIBLY_NOT_OWN_ACTION in c.ambiguities) is hold
        assert [(i.asset, i.side.value, i.closed_at) for i in it.context.ideas.values()] == [("TLT", "LONG", None)]
