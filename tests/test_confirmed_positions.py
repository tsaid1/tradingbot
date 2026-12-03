"""[interpreter] follow_confirmed_positions (default off): the publisher's stated book as read (P)
and the bot's confirmed position (F, the execution ledger) are kept apart; a later exit or stop change
on an asset where the publisher's book has no open idea reaches the one idea the publisher stated
closed while the bot still holds its shares, and the gateway decides it with every usual check.

Invented text and prices only; every service test runs the real mock path (RuntimeService.run_once,
SimBroker, temporary files) through tests/confirmed_position_harness.py.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from _negated_exit_rule import negated_exit_rule_off
from confirmed_position_harness import OPENERS, SequenceRun, run_sequence

from tradingbot.models import Action, PositionSide
from tradingbot.runtime.config import InterpreterConfig, parse_config
from tradingbot.runtime.store import _encode
from tradingbot.source_events import Provenance, SourcePost
from tradingbot.tkl_interpreter import (
    ConfirmedIdea,
    IdeaView,
    MessageClass,
    PointInTimeContext,
    TklInterpreter,
)

REPO = Path(__file__).resolve().parents[1]
IDENTITY = REPO / "fixtures" / "confirmed_positions" / "sequences_aa7a902.json"

CLOSE = "$TLT: Closing our long here."
RAISE = "$TLT: Raising our stop to $87.00."
MIXED = "$TLT: We are not closing, raising our stop to $87.00."
HALTED_CLOSE = {"text": CLOSE, "halt": True}
REOPEN = "We are now long $TLT at $88.50. Stop: $86.50. Target: $95.00."
ADD = "$TLT: Adding to our long at $88.50."
HELD = "9000:a1"   # the opener's idea id: "<source_id>:<action_id>"
MULTI = "MULTIPLE_CONFIRMED_POSITIONS_OF_STATED_CLOSED_IDEAS"


def _statuses(step: dict) -> list[tuple[str, str]]:
    return [(a["action"], a["status"]) for a in step["actions"]]


def _reasons(step: dict) -> list[list[str]]:
    return [a["reasons"] for a in step["actions"]]


# ----------------------------------------------------------------------------- switch and plumbing

def test_switch_defaults_off_and_refuses_a_non_boolean():
    assert InterpreterConfig().follow_confirmed_positions is False
    assert InterpreterConfig(follow_confirmed_positions=True).follow_confirmed_positions is True
    with pytest.raises(ValueError):
        InterpreterConfig(follow_confirmed_positions="perhaps")


@pytest.mark.parametrize("follow", [None, False, True])
def test_service_passes_a_ledger_reader_only_when_the_switch_is_on(tmp_path, follow):
    run = SequenceRun(tmp_path, [OPENERS["long"]], follow=follow)
    try:
        reader = run.service.interpreter.confirmed_positions
        if not follow:
            assert reader is None
        else:
            assert reader() == {}
            run.run_until(30)
            assert reader() == {HELD: ConfirmedIdea(side=PositionSide.LONG, quantity=2, status="OPEN",
                                                    single_contract=True)}   # an ETF lot
    finally:
        run.close()


def test_config_file_key_parses(tmp_path):
    raw = {"mode": "mock", "paths": {"state_dir": "s", "halt_file": "h", "mapping_file": "m"},
           "source": {"kind": "replay", "file": "p"}, "interpreter": {"follow_confirmed_positions": True}}
    from confirmed_position_harness import EXECUTION, POLICY, SERVICE
    raw.update(service=dict(SERVICE), policy=dict(POLICY), execution=dict(EXECUTION))
    assert parse_config(raw, base=tmp_path).interpreter.follow_confirmed_positions is True


# ----------------------------------------------------------------------------- interpreter level

T0 = datetime(2026, 3, 2, 15, 0, tzinfo=UTC)


def _sp(text: str, minutes: int, pid: str = "p") -> SourcePost:
    at = T0 + timedelta(minutes=minutes)
    return SourcePost(source_id=pid, post_id=pid, revision=1, author_id="4242", verified_author=True, text=text,
                      text_complete=True, published_at=at, received_at=at + timedelta(seconds=2),
                      provenance=Provenance.SYNTHETIC)


def _context(closed_minutes: int | None = 5, side: PositionSide = PositionSide.LONG) -> PointInTimeContext:
    ctx = PointInTimeContext()
    ctx.ideas["o:a1"] = IdeaView(idea_id="o:a1", source_id="o", asset="TLT", side=side, opened_at=T0,
                                 closed_at=None if closed_minutes is None else T0 + timedelta(minutes=closed_minutes),
                                 stop_price="86.00")
    return ctx


def _interp(ctx, held):
    calls = []

    def reader():
        calls.append(1)
        return dict(held)
    return TklInterpreter(context=ctx, confirmed_positions=reader), calls


# An ETF lot: one contract in its family (the only kind R3 and R4 act on).
LONG2 = {"o:a1": ConfirmedIdea(side=PositionSide.LONG, quantity=2, status="OPEN", single_contract=True)}


# A past-tense exit is a report, never routed to the lot: tests/test_exit_report_alert.py.
@pytest.mark.parametrize("text, action", [(RAISE, Action.MODIFY), (CLOSE, Action.CLOSE),
                                          ("$TLT: Selling half here.", Action.REDUCE)])
def test_r1_exit_or_stop_change_refers_to_the_bot_held_stated_closed_idea(text, action):
    ctx = _context()
    before = _encode(ctx)
    interp, calls = _interp(ctx, LONG2)
    out = interp.interpret(_sp(text, 10))
    c, a = out.classifications[0], out.parsed.actions[0]
    assert a.action == action and a.idea_reference == "o:a1" and a.ambiguities == []
    assert a.reason.endswith("/confirmed_position")
    assert c.idea_reference is None                 # the publisher's book: no open idea (P stays as read)
    assert c.message_class in (MessageClass.MODIFY, MessageClass.CLOSE, MessageClass.REDUCE)
    assert calls == [1]                              # one ledger snapshot per post
    assert _encode(ctx) == before                    # interpret never writes the context
    assert interp.interpret(_sp(text, 10)) == out    # and is repeatable


@pytest.mark.parametrize("held", [
    {},                                                                                  # nothing held
    {"o:a1": ConfirmedIdea(side=PositionSide.LONG, quantity=0, status="CLOSED")},       # flat in the ledger
    {"o:a1": ConfirmedIdea(side=PositionSide.LONG, quantity=0, status="PENDING")},      # entry working, unfilled
    {"o:a1": ConfirmedIdea(side=PositionSide.SHORT, quantity=2, status="OPEN")},        # another side
])
def test_r1_needs_a_confirmed_position_on_the_same_side(held):
    interp, _ = _interp(_context(), held)
    a = interp.interpret(_sp(CLOSE, 10)).parsed.actions[0]
    assert a.idea_reference is None and a.ambiguities == ["NO_OPEN_IDEA_IN_CONTEXT"]


def test_r1_wrong_side_instruction_stays_unresolved():
    interp, _ = _interp(_context(), LONG2)
    a = interp.interpret(_sp("$TLT: Covering our short here.", 10)).parsed.actions[0]
    assert a.idea_reference is None and a.ambiguities == ["NO_OPEN_IDEA_IN_CONTEXT"]


def test_r2_an_addition_never_resolves_to_a_stated_closed_idea():
    interp, _ = _interp(_context(), LONG2)
    a = interp.interpret(_sp(ADD, 10)).parsed.actions[0]
    assert a.action == Action.ADD and a.idea_reference is None and a.ambiguities == ["NO_OPEN_IDEA_IN_CONTEXT"]


def test_r1_point_in_time_a_close_stated_later_is_not_seen():
    # The close was stated at minute 20; a post published at minute 10 still sees the idea open and
    # refers to it the ordinary way (no confirmed-position marker).
    interp, _ = _interp(_context(closed_minutes=20), LONG2)
    out = interp.interpret(_sp(RAISE, 10))
    assert out.classifications[0].idea_reference == "o:a1"
    assert not out.parsed.actions[0].reason.endswith("/confirmed_position")


def test_r1_recap_and_conditional_are_unchanged():
    interp, _ = _interp(_context(), LONG2)
    off = TklInterpreter(context=_context())
    for text in ("Yesterday we closed our $TLT long at $88.50.", "If $TLT reaches $91.30 we will close the long."):
        assert interp.interpret(_sp(text, 10)) == off.interpret(_sp(text, 10))


def test_r1_two_bot_held_stated_closed_ideas_keep_the_multiple_hold():
    ctx = _context()
    ctx.ideas["q:a1"] = IdeaView(idea_id="q:a1", source_id="q", asset="TLT", side=PositionSide.LONG,
                                 opened_at=T0 + timedelta(minutes=1), closed_at=T0 + timedelta(minutes=6))
    held = {**LONG2, "q:a1": ConfirmedIdea(side=PositionSide.LONG, quantity=2, status="OPEN")}
    interp, _ = _interp(ctx, held)
    a = interp.interpret(_sp(CLOSE, 10)).parsed.actions[0]
    assert a.idea_reference is None and a.ambiguities == [MULTI]


def test_switch_off_interpreter_ignores_the_ledger():
    off = TklInterpreter(context=_context())
    a = off.interpret(_sp(CLOSE, 10)).parsed.actions[0]
    assert a.idea_reference is None and a.ambiguities == ["NO_OPEN_IDEA_IN_CONTEXT"]


# ----------------------------------------------------------------------------- the owner's sequences (mock path)

def _end(step: dict) -> tuple:
    return step["position"], step["stops"]


def test_a_mixed_sentence_then_stop_change_then_close():
    posts = [MIXED, RAISE, CLOSE]
    off = run_sequence(posts, follow=None)
    on = run_sequence(posts, follow=True)
    # Since the negated-close fix (NEGATED EXITS) the mixed sentence is the stop change it states: the
    # negated close is no instruction, the publisher's idea stays open, the stop moves alone. (On aa7a902 the
    # false CLOSE and the MODIFY failed together as a group, the idea was marked closed in the book and every
    # later instruction was held with NO_OPEN_IDEA_IN_CONTEXT unless the switch's R1 recovered the lot:
    # fixtures/confirmed_positions/sequences_aa7a902.json keeps that record.)
    for run in (off, on):
        assert _statuses(run[1]) == [("NO_TRADE", "NO_TRADE"), ("MODIFY", "EXECUTED")]
        assert run[1]["stop_changes"] == ["STOP 86.00->87.00"] and run[1]["orders"] == []
        assert run[1]["publisher"] == [f"{HELD} LONG open stop 87.00"]
        assert run[1]["ledger"] == [f"{HELD} LONG 2 OPEN stop 87.00"]
        assert _statuses(run[2]) == [("MODIFY", "EXECUTED")] and run[2]["targets"] == [f"MODIFY->{HELD}"]
        assert run[3]["orders"] == ["SELL 2 LMT @87.62 RO"] and _statuses(run[3]) == [("CLOSE", "EXECUTED")]
        assert _end(run[3]) == ([], []) and run[3]["ledger"] == []
        assert run[3]["publisher"] == [f"{HELD} LONG closed stop 87.00"]
    assert off == on   # no stated close, so nothing for the switch to recover


@pytest.mark.parametrize("held_close", [
    HALTED_CLOSE,
    {"text": CLOSE, "bid": "87.50", "ask": "90.00"},       # spread too wide
    {"text": CLOSE, "submit": "REJECT"},                    # the broker rejected the exit
])
def test_b_genuine_close_not_carried_out_then_stop_change_then_close(held_close):
    posts = [held_close, {"text": RAISE, "market": "88.50"}, CLOSE]
    off = run_sequence(posts, follow=None)
    on = run_sequence(posts, follow=True)
    for run in (off, on):
        assert run[1]["position"] == ["TLT +2"] and run[1]["ledger"][0].startswith(f"{HELD} LONG 2 OPEN")
        assert run[1]["publisher"] == [f"{HELD} LONG closed stop 86.00"]
    assert [s["actions"][0]["status"] for s in off[2:]] == ["HOLD", "HOLD"]
    assert off[3]["position"] == ["TLT +2"]
    assert on[2]["targets"] == [f"MODIFY->{HELD}"] and on[3]["targets"] == [f"CLOSE->{HELD}"]
    if held_close.get("submit") == "REJECT":
        # the rejected exit had taken the stop off (netting); since the rejected-exit protection fix
        # the stop is placed again (a new order) when the exit ends, so the amendment moves it
        # (before that fix: no stop to move, the amendment ended EXCEPTION)
        for r in (off, on):
            assert r[1]["stops"] == ["TLT SELL 2 STOP 86.00"] and r[1]["working"] == []
    assert on[2]["stop_changes"] == ["STOP 86.00->87.00"]
    assert on[2]["actions"][0]["status"] == "EXECUTED"
    assert on[3]["orders"] == ["SELL 2 LMT @87.62 RO"] and _end(on[3]) == ([], [])


def test_c_short_mirror():
    posts = [{"text": "$TLT: Covering our short here.", "halt": True}, "$TLT: Lowering our stop to $90.50.",
             "$TLT: Covering our short here."]
    off = run_sequence(posts, follow=None, context="short")
    on = run_sequence(posts, follow=True, context="short")
    assert off[3]["position"] == ["TLT -2"] and off[3]["stops"] == ["TLT BUY 2 STOP 91.50"]
    assert on[2]["stop_changes"] == ["STOP 91.50->90.50"]
    assert on[3]["orders"] == ["BUY 2 LMT @89.38 RO"] and _end(on[3]) == ([], [])


def test_e_the_gateway_still_decides_a_recovered_idea_as_an_ordinary_one():
    later = ["$TLT: Lowering our stop to $85.00.", "$TLT: Raising our stop to $89.00.", "$TLT: Covering our short here."]
    ordinary = run_sequence(later, follow=True)
    recovered = run_sequence([HALTED_CLOSE, *later], follow=True)
    # (i) a widening and a stop beyond the market are refused the same way; (iii) a wrong-side
    # instruction is held as today (no idea on that side)
    assert [_statuses(s) + _reasons(s) for s in ordinary[1:]] == [_statuses(s) + _reasons(s) for s in recovered[2:]]
    assert _reasons(recovered[2]) == [["STOP_WIDENING_REQUIRES_POLICY_REVIEW"]]
    assert _reasons(recovered[3]) == [["STOP_ON_WRONG_SIDE_OF_MARKET"]]
    assert _reasons(recovered[4]) == [["SOURCE_AMBIGUITIES", "NO_OPEN_IDEA_IN_CONTEXT"]]
    assert recovered[4]["position"] == ["TLT +2"] and recovered[4]["stops"] == ["TLT SELL 2 STOP 86.00"]


def test_e_stopped_out_between_the_held_close_and_the_later_close():
    posts = [HALTED_CLOSE, {"text": "$TLT: Rough session for bonds.", "market": "85.50"},
             {"text": CLOSE, "market": "85.50"}]
    on = run_sequence(posts, follow=True)
    assert on[2]["position"] == [] and on[2]["ledger"] == []           # the broker's stop filled
    assert on[3]["orders"] == [] and _reasons(on[3]) == [["SOURCE_AMBIGUITIES", "NO_OPEN_IDEA_IN_CONTEXT"]]


def test_f_restart_between_the_held_close_and_the_later_instruction():
    posts = [HALTED_CLOSE, {"text": RAISE, "restart": True}, CLOSE]
    on = run_sequence(posts, follow=True)
    assert on[2]["stop_changes"] == ["STOP 86.00->87.00"]
    assert on[3]["orders"] == ["SELL 2 LMT @87.62 RO"] and _end(on[3]) == ([], [])


def test_legacy_two_bot_held_lots_when_the_switch_is_turned_on():
    # Built with the switch OFF (a held close, a reopening on top, a second held close), then the
    # service restarts with the switch on: two stated-closed ideas the bot still holds -> held.
    posts = [HALTED_CLOSE, REOPEN, HALTED_CLOSE, {"text": RAISE, "restart": True, "follow": True}, CLOSE]
    run = run_sequence(posts, follow=None)
    assert run[3]["position"] == ["TLT +4"] and len(run[3]["ledger"]) == 2
    for step in run[4:]:
        assert step["orders"] == [] and step["stop_changes"] == []
        assert _reasons(step) == [["SOURCE_AMBIGUITIES", MULTI]]


@pytest.mark.parametrize("submit, quantity", [("REST", None), ("PARTIAL", 1)])
def test_approved_close_left_working_then_the_publisher_closes_again(submit, quantity):
    posts = [{"text": CLOSE, "submit": submit, "submit_quantity": quantity}, CLOSE]
    on = run_sequence(posts, follow=True)
    assert on[1]["working"] == ["TLT SELL 2 LMT @87.62 RO"]
    assert on[2]["targets"] == [f"CLOSE->{HELD}"]
    assert on[2]["position"] == [] and on[2]["working"] == [] and on[2]["ledger"] == []   # never short


# ----------------------------------------------------------------------------- stored context

def test_stored_context_has_the_aa7a902_shape_and_reloads(tmp_path):
    """The switch adds no stored field: the context written with the switch on is the dataclasses and
    fields of aa7a902 (an older build loads it), and a restart reloads it (test_f). The one field added
    since is the NEGATED EXITS mark (``kept_open``, empty here): an older build's decoder reads only the
    fields it knows, so it loads such a context too, without the marks."""
    run = SequenceRun(tmp_path, [OPENERS["long"], CLOSE], follow=True)
    try:
        run.run_until(90)
        stored = json.dumps(_encode(run.service.interpreter.context))
    finally:
        run.close()
    names = {(d["$dc"], tuple(sorted(d["f"]))) for d in _walk(json.loads(stored))}
    assert names == {
        ("PointInTimeContext", ("ideas", "intents", "kept_open", "observed_posts", "seen_posts")),
        ("IdeaView", ("asset", "closed_at", "idea_id", "opened_at", "side", "source_id", "stop_price",
                      "target_price")),
    }


def _walk(value):
    if isinstance(value, dict):
        if "$dc" in value:
            yield value
        for v in value.values():
            yield from _walk(v)
    elif isinstance(value, list):
        for v in value:
            yield from _walk(v)


# ----------------------------------------------------------------------------- OFF identity

# The sequences whose record the negated-close fix (NEGATED EXITS) changes: each holds a negated close (no
# instruction now) or a double negation (held now, the publisher's book left as it was). Their new record is
# fixtures/confirmed_positions/sequences_negated_close.json; aa7a902's stays in sequences_aa7a902.json.
NEGATED_CLOSE = json.loads((REPO / "fixtures" / "confirmed_positions" / "sequences_negated_close.json")
                           .read_text(encoding="utf-8"))["results"]


def _identity_jobs():
    data = json.loads(IDENTITY.read_text(encoding="utf-8"))
    return [(job, res) for job, res in zip(data["jobs"], data["results"], strict=True)]


def _record(job: dict, expected: dict) -> list[dict]:
    """aa7a902's record, or the negated-close fix's record for the sequences it changes."""
    return NEGATED_CLOSE[job["id"]]["steps"] if job["id"] in NEGATED_CLOSE else expected["steps"]


@pytest.mark.parametrize("job, expected", _identity_jobs(), ids=lambda x: x["id"] if isinstance(x, dict) and "id" in x else "")
def test_switch_absent_is_identical_to_aa7a902(job, expected):
    """The reviewer's 17 invented sequences: every per-post record (reading, targets, statuses,
    reasons, orders with child legs, stop changes, position, stops, ledger, publisher book) equals
    the record aa7a902 produced (fixtures/confirmed_positions/sequences_aa7a902.json), except the five
    the negated-close fix changes, which equal their new record."""
    assert run_sequence(job["posts"], follow=None, context=job["context"]) == _record(job, expected)


@pytest.mark.parametrize("index", [0, 4, 8, 11, 12])
def test_switch_false_is_identical_to_aa7a902(index):
    job, expected = _identity_jobs()[index]
    assert run_sequence(job["posts"], follow=False, context=job["context"]) == _record(job, expected)


@pytest.mark.parametrize("job_id", sorted(NEGATED_CLOSE))
def test_the_sequences_the_negated_exit_rule_changes_are_aa7a902s_with_the_rule_off(job_id):
    jobs = {job["id"]: (i, job, res) for i, (job, res) in enumerate(_identity_jobs())}
    assert sorted(NEGATED_CLOSE) == ["S03a_double_neg_then", "S05b_negclose_then_close",
                                     "S09d_negclose_then_followups", "S12_trace3_then",
                                     "S17_held_close_then_reopen_then_stop"]
    index, job, expected = jobs[job_id]
    first = NEGATED_CLOSE[job_id]["first_changed_step"]
    assert NEGATED_CLOSE[job_id]["index"] == index and first == 1   # the opener's record is unchanged
    assert NEGATED_CLOSE[job_id]["steps"][:first] == expected["steps"][:first]
    with negated_exit_rule_off():
        assert run_sequence(job["posts"], follow=None, context=job["context"]) == expected["steps"]


# ----------------------------------------------------------------------------- R3 / R4 (second commit)

OPEN_TEXT = "We are now long $TLT at $88.50. Stop: $86.50. Target: $95.00."


def test_r3_an_opening_over_a_bot_held_stated_closed_lot_is_held():
    interp, _ = _interp(_context(), LONG2)
    a = interp.interpret(_sp(OPEN_TEXT, 10)).parsed.actions[0]
    assert a.action == Action.OPEN and a.ambiguities == ["CONFIRMED_POSITION_OF_STATED_CLOSED_IDEA"]


@pytest.mark.parametrize("held", [
    {}, {"o:a1": ConfirmedIdea(side=PositionSide.LONG, quantity=0, status="CLOSED")},
])
def test_r3_needs_the_bot_to_hold_the_lot(held):
    interp, _ = _interp(_context(), held)
    assert interp.interpret(_sp(OPEN_TEXT, 10)).parsed.actions[0].ambiguities == []


def test_r3_other_side_is_left_to_the_existing_opposite_idea_check():
    interp, _ = _interp(_context(), LONG2)
    text = "We are now short $TLT at $88.50. Stop: $91.00. Target: $84.00."
    assert interp.interpret(_sp(text, 10)).parsed.actions[0].ambiguities == []


def _reopened_context() -> PointInTimeContext:
    ctx = _context()   # o:a1 stated closed at minute 5, the bot still holds it
    ctx.ideas["x:a1"] = IdeaView(idea_id="x:a1", source_id="x", asset="TLT", side=PositionSide.LONG,
                                 opened_at=T0 + timedelta(minutes=7), stop_price="86.50")
    return ctx


@pytest.mark.parametrize("text", [RAISE, CLOSE, "$TLT: Selling half here."])
def test_r4_exit_or_stop_change_acts_on_the_bot_held_lot_and_reads_the_publisher_idea(text):
    interp, _ = _interp(_reopened_context(), LONG2)
    out = interp.interpret(_sp(text, 10))
    assert out.classifications[0].idea_reference == "x:a1"     # P: the publisher's open idea
    assert out.parsed.actions[0].idea_reference == "o:a1"      # F: the lot the bot holds
    assert out.parsed.actions[0].ambiguities == []


@pytest.mark.parametrize("x_status", [
    ConfirmedIdea(side=PositionSide.LONG, quantity=0, status="PENDING"),   # its entry is working
    ConfirmedIdea(side=PositionSide.LONG, quantity=2, status="OPEN"),      # the bot holds the new idea
])
def test_r4_does_not_redirect_when_the_publisher_idea_is_held_or_working(x_status):
    interp, _ = _interp(_reopened_context(), {**LONG2, "x:a1": x_status})
    a = interp.interpret(_sp(CLOSE, 10)).parsed.actions[0]
    assert a.idea_reference == "x:a1"


def test_r4_never_redirects_an_addition():
    interp, _ = _interp(_reopened_context(), LONG2)
    a = interp.interpret(_sp(ADD, 10)).parsed.actions[0]
    assert a.action == Action.ADD and a.idea_reference == "x:a1"   # the gateway holds it (nothing held)


def _d_posts(close_text=CLOSE, reopen=REOPEN, add=ADD, stop="$TLT: Raising our stop to $87.50.",
             fresh="We are now long $TLT at $88.50. Stop: $86.00. Target: $95.00.", restart=False):
    return [{"text": close_text, "halt": True}, reopen, add, {"text": stop, "restart": restart}, close_text,
            fresh, "$TLT: Raising our stop to $87.00." if "long" in fresh else "$TLT: Lowering our stop to $90.50."]


@pytest.mark.parametrize("restart", [False, True])
def test_d_held_close_reopen_add_stop_close_then_a_new_opening(restart):
    off = run_sequence(_d_posts(restart=restart), follow=None)
    on = run_sequence(_d_posts(restart=restart), follow=True)
    # before: a second lot on top of the old one; the old lot survives the publisher's close
    assert off[2]["position"] == ["TLT +4"] and off[3]["position"] == ["TLT +6"]
    assert off[5]["position"] == ["TLT +2"] and off[5]["stops"] == ["TLT SELL 2 STOP 86.00"]
    # after: R3 holds the reopening; the add is held (nothing held of the new idea); R4 takes the
    # stop change and the close to the lot the bot holds; the publisher's book closes its idea
    assert _reasons(on[2]) == [["SOURCE_AMBIGUITIES", "CONFIRMED_POSITION_OF_STATED_CLOSED_IDEA"]]
    assert on[2]["position"] == ["TLT +2"] and on[2]["publisher"][1] == "9002:a1 LONG open stop 86.50"
    assert _reasons(on[3]) == [["REFERENCED_ACTIVE_IDEA_NOT_FOUND"]] and on[3]["position"] == ["TLT +2"]
    assert on[4]["stop_changes"] == ["STOP 86.00->87.50"] and on[4]["targets"] == [f"MODIFY->{HELD}"]
    assert on[5]["orders"] == ["SELL 2 LMT @87.62 RO"] and _end(on[5]) == ([], [])
    assert on[5]["publisher"] == [f"{HELD} LONG closed stop 86.00", "9002:a1 LONG closed stop 87.50"]
    # a completely new opening later executes normally, and its follow-up reaches it
    assert on[6]["orders"] == ["BUY 2 LMT @88.50", "child:SELL 2 LMT @95.00 RO", "child:SELL 2 STP @86.00 RO"]
    assert on[7]["stop_changes"] == ["STOP 86.00->87.00"] and on[7]["targets"] == ["MODIFY->9006:a1"]
    assert on[7]["position"] == ["TLT +2"]


def test_d_short_mirror():
    posts = _d_posts(close_text="$TLT: Covering our short here.",
                     reopen="We are now short $TLT at $88.50. Stop: $91.00. Target: $84.00.",
                     add="$TLT: Adding to our short at $88.50.", stop="$TLT: Lowering our stop to $90.75.",
                     fresh="We are now short $TLT at $88.50. Stop: $91.50. Target: $84.00.")
    on = run_sequence(posts, follow=True, context="short")
    assert _reasons(on[2]) == [["SOURCE_AMBIGUITIES", "CONFIRMED_POSITION_OF_STATED_CLOSED_IDEA"]]
    assert on[3]["position"] == ["TLT -2"]
    assert on[4]["stop_changes"] == ["STOP 91.50->90.75"]
    assert on[5]["orders"] == ["BUY 2 LMT @89.38 RO"] and _end(on[5]) == ([], [])
    assert on[6]["orders"][0] == "SELL 2 LMT @88.50" and on[7]["stop_changes"] == ["STOP 91.50->90.50"]


def test_r3_holds_a_reopening_over_legacy_lots():
    posts = [HALTED_CLOSE, REOPEN, HALTED_CLOSE, {"text": REOPEN, "restart": True, "follow": True}]
    run = run_sequence(posts, follow=None)
    assert run[4]["orders"] == [] and run[4]["position"] == ["TLT +4"]
    assert _reasons(run[4]) == [["SOURCE_AMBIGUITIES", "CONFIRMED_POSITION_OF_STATED_CLOSED_IDEA", MULTI]]


# ----------------------------------------------------------------------------- review fixes (F1-F3)

# F1: R3 and R4 never act across contracts. A lot in a month- or strike-selected family is not
# single-contract, so neither rule fires for it; R1 (same idea, so same contract) still does.

FUT_LOT = {"o:a1": ConfirmedIdea(side=PositionSide.LONG, quantity=2, status="OPEN", single_contract=False)}


def test_f1_r3_and_r4_ignore_a_lot_that_is_not_single_contract():
    interp, _ = _interp(_context(), FUT_LOT)
    assert interp.interpret(_sp(OPEN_TEXT, 10)).parsed.actions[0].ambiguities == []        # no R3
    interp, _ = _interp(_reopened_context(), FUT_LOT)
    a = interp.interpret(_sp(CLOSE, 10)).parsed.actions[0]
    assert a.idea_reference == "x:a1" and not a.reason.endswith("/confirmed_position")    # no R4
    interp, _ = _interp(_context(), FUT_LOT)
    assert interp.interpret(_sp(CLOSE, 10)).parsed.actions[0].idea_reference == "o:a1"   # R1 still


def test_f1_single_contract_is_read_from_the_ledger_records():
    from tradingbot.runtime.service import _single_contract_lot
    etf = '{"symbol": "TLT", "asset_class": "ETF", "sec_type": "STK"}'
    fut = '{"symbol": "QOF", "asset_class": "FUTURE", "sec_type": "FUT", "expiry": "20260708"}'
    opt = '{"symbol": "QSTK", "asset_class": "OPTION", "sec_type": "OPT", "strike": "105", "right": "C"}'
    assert _single_contract_lot(etf, None) is True
    assert _single_contract_lot(etf, '{"family": "TLT"}') is True
    assert _single_contract_lot(etf, '{"contract_selection": {"rule": "FRONT"}}') is False
    assert _single_contract_lot(fut, None) is False and _single_contract_lot(opt, None) is False
    assert _single_contract_lot(None, None) is False and _single_contract_lot("not json", None) is False


QOIL_CLOSE = "$QOIL: Closing our long here."
QOIL_JUN = "We are now long $QOIL Jun 2026 at 70.12. Stop 68.90. Target 74.00."


@pytest.mark.parametrize("stop", ["70.00", "70.40"])   # the reviewer's E6d and Q3
def test_f1_publisher_jun_idea_never_moves_or_closes_the_bot_jul_lot(stop):
    posts = [{"text": QOIL_CLOSE, "halt": True}, QOIL_JUN, f"$QOIL: Raising our stop to {stop}.", QOIL_CLOSE]
    off = run_sequence(posts, follow=None, context="long_qoil")
    on = run_sequence(posts, follow=True, context="long_qoil")
    jul = "FUT:QOF:20260708:-:-:9202"
    for i in (2, 3, 4):   # exactly as on main: the roll-window hold, then the month is not stated
        assert _statuses(on[i]) == _statuses(off[i]) and _reasons(on[i]) == _reasons(off[i])
        assert on[i]["orders"] == [] and on[i]["stop_changes"] == []
    assert "CONTRACT_SELECTION_AMBIGUOUS" in _reasons(on[3])[0]
    assert on[4]["position"] == [f"{jul} +2"] and on[4]["stops"] == [f"{jul} SELL 2 STOP 69.80"]


def test_f1_r1_on_the_same_contract_in_a_futures_family():
    posts = [{"text": QOIL_CLOSE, "halt": True}, "$QOIL: Raising our stop to 70.40.", QOIL_CLOSE]
    off = run_sequence(posts, follow=None, context="long_qoil")
    on = run_sequence(posts, follow=True, context="long_qoil")
    assert _statuses(off[2]) == [("MODIFY", "HOLD")] and off[3]["position"] != []
    assert on[2]["stop_changes"] == ["STOP 69.80->70.40"] and on[2]["targets"] == [f"MODIFY->{HELD}"]
    assert len(on[3]["orders"]) == 1 and on[3]["orders"][0].endswith("SELL 2 LMT @70.79 RO")
    assert on[3]["position"] == []


def test_f1_a_stated_other_month_is_refused_by_the_existing_contract_check():
    on = run_sequence([{"text": QOIL_CLOSE, "halt": True}, "$QOIL Jun 2026: Closing our long here."],
                      follow=True, context="long_qoil")
    assert on[2]["orders"] == [] and "IDEA_CONTRACT_MISMATCH" in _reasons(on[2])[0]


def test_f1_limit_a_same_month_futures_reopening_stacks_as_on_main():
    """LIMIT (documented): with no R3 in a month-selected family, a reopening in the SAME month is
    decided as on main and stacks a second lot."""
    posts = [{"text": QOIL_CLOSE, "halt": True},
             "We are now long $QOIL Jul 2026 at 71.52. Stop 70.10. Target 75.00."]
    off = run_sequence(posts, follow=None, context="long_qoil")
    on = run_sequence(posts, follow=True, context="long_qoil")
    assert on[2]["position"] == off[2]["position"] == ["FUT:QOF:20260708:-:-:9202 +4"]


# F2: several bot-held stated-closed lots carry a precise code (the reviewer's L2).

def test_f2_l2_two_legacy_lots_block_the_asset_with_the_precise_code():
    posts = [HALTED_CLOSE, REOPEN, HALTED_CLOSE, {"text": REOPEN, "restart": True, "follow": True},
             RAISE, CLOSE, REOPEN, CLOSE]
    run = run_sequence(posts, follow=None)
    for i in (4, 7):   # every opening: R3 and the precise code
        assert _reasons(run[i]) == [["SOURCE_AMBIGUITIES", "CONFIRMED_POSITION_OF_STATED_CLOSED_IDEA", MULTI]]
    for i in (5, 6, 8):   # every exit and stop change: the precise code
        assert _reasons(run[i]) == [["SOURCE_AMBIGUITIES", MULTI]]
    for step in run[4:]:
        assert step["orders"] == [] and step["stop_changes"] == []
        assert step["position"] == ["TLT +4"]
    assert run[8]["stops"] == ["TLT SELL 2 STOP 86.00", "TLT SELL 2 STOP 86.50"]


def _state_with(tmp_path, texts, halted):
    from confirmed_position_harness import OFFSET
    run = SequenceRun(tmp_path, texts, follow=None)
    try:
        for i, halt in enumerate(halted):
            if halt:
                run.config.paths.halt_file.write_text("invented halt\n", encoding="utf-8")
            run.run_until(OFFSET * i + OFFSET / 2)
            if halt:
                run.config.paths.halt_file.unlink()
    finally:
        run.close()
    return run.config.paths.state_dir


@pytest.mark.parametrize("lots, texts, halted, code", [
    (0, [OPENERS["long"]], [False], 0),
    (1, [OPENERS["long"], CLOSE], [False, True], 0),
    (2, [OPENERS["long"], CLOSE, REOPEN, CLOSE], [False, True, False, True], 1),
])
def test_f2_check_script_counts_lots_read_only(tmp_path, capsys, lots, texts, halted, code):
    import hashlib
    import importlib.util
    spec = importlib.util.spec_from_file_location("check_confirmed_positions",
                                                  REPO / "scripts" / "check_confirmed_positions.py")
    chk = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(chk)
    state = _state_with(tmp_path, texts, halted)

    def files():
        return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in state.iterdir()}
    before = files()
    assert chk.main(["check", str(state)]) == code
    assert files() == before                       # nothing written, created or removed
    out = capsys.readouterr().out
    assert "Closing" not in out and "$TLT" not in out   # ids and counts only, never text
    if lots:
        assert f"TLT LONG lots={lots}" in out
    assert out.strip().endswith(f"blocked={1 if lots > 1 else 0}")
    assert chk.main(["check", str(tmp_path / "missing")]) == 2


# F3 (a): INHERITED behaviour, fixed by the negated-close fix. A recovered lot is exactly as exposed to a
# misread exit sentence as an ordinary open lot (the reviewer: 118 of 146 not-own sentences sell it, the
# same 118 as on an ordinary lot). On aa7a902 the negated close below sold an ordinary lot and, with the
# switch on, the recovered lot (after a MISREAD close it moved the bot AWAY from the publisher, who is still
# long). Since NEGATED EXITS it is no instruction: nothing is sold in any of the runs.

MISREAD_EXIT = "$TLT: We are not closing this position."


@pytest.mark.parametrize("held_close", [HALTED_CLOSE, MIXED], ids=["genuine_held_close", "misread_close"])
def test_f3_a_negated_close_after_a_held_close_sells_nothing(held_close):
    off = run_sequence([held_close, MISREAD_EXIT], follow=None)
    on = run_sequence([held_close, MISREAD_EXIT], follow=True)
    ordinary = run_sequence([MISREAD_EXIT], follow=None)
    for step in (ordinary[1], off[2], on[2]):
        assert step["orders"] == [] and step["position"] == ["TLT +2"]
        assert _statuses(step) == [("NO_TRADE", "NO_TRADE")]


# F3 (c): one ledger snapshot per post, also for a post with several follow-up clauses (the reviewer's
# mutant M8, a ledger read per lookup, must fail here).

def test_f3_one_ledger_snapshot_for_a_multi_clause_post():
    interp, calls = _interp(_context(), LONG2)
    out = interp.interpret(_sp("$TLT: Raising our stop to $87.00 and selling half here.", 10))
    acts = [a for a in out.parsed.actions if a.action in (Action.MODIFY, Action.REDUCE)]
    assert len(acts) == 2 and all(a.idea_reference == "o:a1" for a in acts)
    assert calls == [1]
    interp, calls = _interp(_context(), LONG2)
    interp.interpret(_sp(f"{OPEN_TEXT} $TLT: Closing our long here.", 10))
    assert calls == [1]
