"""NEGATED EXITS (tkl_interpreter.py): a negated exit of the publisher's own position is no instruction.

Invented text and prices only. Each form below was read as an exit (or, for the bare verb forms, dropped
as commentary) before this rule; the controls keep their reading. The runtime tests run the mock service
(interpreter -> gateway -> ExecutionCoordinator -> SimBroker) on temporary files: a negated close of an
open idea sends no order and leaves the position and its stop, and the same sentence without the
negation still closes.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from _negated_exit_rule import negated_exit_rule_off
from confirmed_position_harness import run_sequence

from tradingbot import interpreter_hold_eval as ev
from tradingbot.models import PositionSide
from tradingbot.source_events import Provenance, SourcePost
from tradingbot.tkl_interpreter import (
    NEGATION_UNCLEAR,
    ConfirmedIdea,
    IdeaView,
    LexiconExtension,
    PointInTimeContext,
    TklInterpreter,
    group_linked_actions,
)

T0 = datetime(2026, 11, 5, 14, 30, tzinfo=UTC)
OPENERS = {"long": "We are now long $TLT at $88.50. Stop: $86.00. Target: $95.00.",
           "short": "We are now short $TLT at $88.50. Stop: $91.50. Target: $80.00."}
NONE = "COMMENTARY/NO_TRADE"
U = f"[{NEGATION_UNCLEAR}]"


def _post(pid: str, minutes: int, text: str) -> SourcePost:
    at = T0 + timedelta(minutes=minutes)
    return SourcePost(source_id=pid, post_id=pid, revision=1, published_at=at, received_at=at,
                      provenance=Provenance.SYNTHETIC, author_id="publisher", verified_author=True,
                      text=text, text_complete=True)


def _interpreter(context: str, **kwargs) -> TklInterpreter:
    it = TklInterpreter(**kwargs)
    if context in OPENERS:
        it.ingest(_post("9000", 0, OPENERS[context]))
    return it


def read(text: str, context: str = "long", **kwargs) -> list[str]:
    out = _interpreter(context, **kwargs).interpret(_post("9001", 1, text))
    return [f"{c.message_class.value}/{c.underlying.value}" + (f"[{','.join(c.ambiguities)}]" if c.ambiguities else "")
            for c in out.classifications]


def trading(text: str, context: str = "long") -> list[str]:
    """The actions that reach the gateway as instructions (not NO_TRADE), with their ambiguities."""
    out = _interpreter(context).interpret(_post("9001", 1, text))
    return [f"{a.action.value}:{a.timing.value}" + (f"[{','.join(a.ambiguities)}]" if a.ambiguities else "")
            for a in group_linked_actions(out).actions if a.action.value != "NO_TRADE"]


# ----------------------------------------------------------------------------- 1. no instruction

NO_INSTRUCTION = [
    # present tense, the market named before or after, every letter case
    ("long", "We are not closing our $TLT long."),
    ("long", "$TLT: we are not closing."),
    ("long", "We are not closing $TLT here."),
    ("long", "WE ARE NOT CLOSING OUR $TLT LONG."),
    ("long", "we are not closing our $tlt long."),
    ("long", "$TLT: Not closing."),
    ("long", "$TLT: Not exiting the long yet."),
    ("long", "$TLT: Not yet closing the long."),
    ("long", "$TLT: Not closing the long yet."),
    ("long", "$TLT: We are never closing this one."),
    ("long", "$TLT: We are no longer closing the long today."),
    ("long", "$TLT: We are not closing out the long."),
    ("long", "$TLT: Not closing at $94.00 either."),
    ("long", "$TLT: We are not out of $TLT."),
    ("long", "$TLT: We are not getting out of $TLT."),
    # either word order
    ("long", "The $TLT long: we are not closing it."),
    ("long", "Our $TLT long, we are not closing."),
    # reductions, "selling", "taking profits", "cutting"
    ("long", "$TLT: We are not selling half here."),
    ("long", "$TLT: Not closing half."),
    ("long", "$TLT: Not taking profits here."),
    ("long", "$TLT: We are not taking full profits here."),
    ("long", "$TLT: We are not trimming the long."),
    ("long", "$TLT: We are not reducing the position."),
    ("long", "$TLT: Not scaling out yet."),
    ("long", "$TLT: We are not cutting the long."),
    ("long", "$TLT: We are not cutting our losses."),
    # contractions, with and without the apostrophe
    ("long", "$TLT: We aren't closing the long."),
    ("long", "$TLT: We aren’t closing the long."),
    ("long", "$TLT: We're not closing the long."),
    ("long", "$TLT: We won't be closing the long."),
    ("long", "$TLT: We will not be closing the long here."),
    ("long", "$TLT: We arent closing the long."),
    ("long", "$TLT: We wont be closing the long."),
    # an insertion, the inversion, fillers
    ("long", "$TLT: We are not, as some think, closing."),
    ("long", "$TLT: Never would we be closing here."),
    ("long", "$TLT: We are not in any hurry to be closing."),
    # other negators
    ("long", "$TLT: We have no intention of closing."),
    ("long", "$TLT: No way we're closing here."),
    ("long", "$TLT: Don't expect us to be taking profits."),
    ("long", "$TLT: We are nowhere near closing."),
    ("long", "$TLT: No closing yet."),
    # instead-forms
    ("long", "$TLT: We are holding rather than closing."),
    ("long", "$TLT: Holding instead of taking profits."),
    ("long", "$TLT: We held without closing any of it."),
    ("long", "$TLT: We are far from exiting."),
    # plans: the exit infinitive
    ("long", "$TLT: We have no plan to close the long."),
    ("long", "$TLT: We do not plan to exit the long."),
    ("long", "$TLT: We dont plan to exit."),
    ("long", "$TLT: We are not looking to close the long."),
    ("long", "$TLT: We don't plan to take profits."),
    # past tense: a negated report is no exit announcement and no stop-out
    ("long", "$TLT: We have not closed the long."),
    ("long", "$TLT: We haven't closed the long."),
    ("long", "$TLT: We haven't taken profits on the long yet."),
    ("long", "$TLT: We have not exited."),
    ("long", "$TLT: We have not been stopped out."),
    ("long", "$TLT: No stop triggered, still long."),
    # the short side
    ("short", "$TLT: We are not covering the short."),
    ("short", "$TLT: We never covered."),
    # one negation, several verbs ("or", "nor", "and"; a negated verb outside the lexicon before "or")
    ("long", "$TLT: Not trimming or adding to the long at $89.00."),
    ("long", "$TLT: We are not trimming nor adding to the long at $89.00."),
    ("long", "$TLT: We are neither trimming nor adding."),
    ("long", "$TLT: Not adding or trimming."),
    ("long", "$TLT: We are not buying or selling half here."),
    ("long", "$TLT: Not trimming the long or adding to it at $89.00."),
    ("long", "$TLT: We are not adding, or trimming the long."),
    # the market's own close, negated: its subject is the market (a ticker, a series, bonds, price, it)
    ("long", "$TLT: $TLT is not closing above $90.00."),
    ("long", "$TLT is not closing above $90.00 today."),
    ("long", "$TLT is not closing at the highs today."),
    ("long", "$TLT: Price is not closing above $90.00 today."),
    ("long", "$TLT: It is not closing above $90.00 today."),
    ("long", "$TLT: Bonds are not closing above $90.00 today."),
    # a "?" that belongs to another clause, or a declarative sentence with a "?"
    ("long", "$TLT: Not closing, any questions?"),
    ("long", "$TLT: We are not closing?"),
]


@pytest.mark.parametrize("context, text", NO_INSTRUCTION, ids=[t for _c, t in NO_INSTRUCTION])
def test_a_negated_exit_is_no_instruction(context, text):
    assert read(text, context) == [NONE]
    assert trading(text, context) == []


# ----------------------------------------------------------------------------- 2. the real verb is read

# A stop change, reduction or close beside the negated exit, plainly the publisher's own (no negator word, the
# publisher or no subject, only connectives before its verb, no "?", no price of its own on an exit): read.
REAL_VERB = [
    ("$TLT: We are not closing, raising our stop to $87.00.", [NONE, "MODIFY/MODIFY"]),
    ("$TLT: We are not trimming, or rather closing the whole long.", [NONE, "CLOSE/CLOSE"]),
    ("$TLT: We are not trimming, or, rather, closing the whole long.", [NONE, "CLOSE/CLOSE"]),
    ("$TLT: Not trimming, closing the whole long.", [NONE, "CLOSE/CLOSE"]),
    ("$TLT: Taking profits on half, not closing.", ["REDUCE/REDUCE", NONE]),
    ("$TLT: Rather than closing half, closing the whole long.", [NONE, "CLOSE/CLOSE"]),
    ("$TLT: Not adding, not trimming, closing the long.", [NONE, "CLOSE/CLOSE"]),
    ("$TLT: Not stopped out but out of $TLT anyway.", ["CLOSE/CLOSE"]),
    ("$TLT: We are not exiting the whole long, just selling half.", [NONE, "REDUCE/REDUCE"]),
    ("$TLT: Raising our stop to $87.00, we are not closing.", ["MODIFY/MODIFY", NONE]),
    ("$TLT: We are not closing, and our stop is now at $87.00.", [NONE, "MODIFY/MODIFY"]),
    ("$TLT: Not closing, stop raised to $87.00.", [NONE, "MODIFY/MODIFY"]),
    ("$TLT: Others say we are not closing, but we are closing the long here.", [NONE, "CLOSE/CLOSE"]),
    ("$TLT: Not trimming here, or at $89.00, but closing the whole long.", [NONE, "CLOSE/CLOSE"]),
]


@pytest.mark.parametrize("text, expected", REAL_VERB, ids=[t for t, _e in REAL_VERB])
def test_a_negated_exit_beside_a_real_verb_reads_the_real_one(text, expected):
    assert read(text) == expected
    assert not any(a.endswith(U) for a in trading(text))


# NOTHING IS RELEASED BY REMOVING A NEGATED EXIT (1): every opening or addition of the sentence is held, the
# clause's own other verb and every partner clause, whatever its subject, wording or market. Main read the
# false exit and held the addition with it in its atomic group (or sold the whole long).
RULE_1_HELD = [
    ("long", "$TLT: Not trimming but adding to the long at $89.00.", [f"ADD/ADD{U}"]),
    ("long", "$TLT: Not trimming the long or the short but adding to it at $89.00.", [f"ADD/ADD{U}"]),
    ("long", "$TLT: Not trimming, adding to the long at $89.00.", [NONE, f"ADD/ADD{U}"]),
    ("long", "$TLT: Not trimming, then adding to the long at $89.00.", [NONE, f"ADD/ADD{U}"]),
    ("long", "$TLT: We are not trimming and we are adding to the long at $89.00.", [NONE, f"ADD/ADD{U}"]),
    ("long", "$TLT: We are not closing, and we are adding to the long at $89.00.", [NONE, f"ADD/ADD{U}"]),
    ("long", "$TLT: We never closed early before, we are adding to the long at $89.00.", [NONE, f"ADD/ADD{U}"]),
    ("long", "$TLT: Adding to the long at $89.00, not closing.", [f"ADD/ADD{U}", NONE]),
    ("long", "$TLT: We have not been stopped out, adding to the long at $89.00.", [NONE, f"ADD/ADD{U}"]),
    ("long", "$TLT: Dealers are not trimming but adding to longs at $89.00.", [f"ADD/ADD{U}"]),
    ("long", "$TLT: Not trimming, but neither are we adding to the long at $89.00.", [NONE, f"ADD/ADD{U}"]),
    ("long", "$TLT: We are not closing, and we are not considering adding to the long at $89.00.", [NONE, f"ADD/ADD{U}"]),
    ("long", "$TLT: We are not closing, and we refuse to be adding to the long at $89.00.", [NONE, f"ADD/ADD{U}"]),
    ("long", "$TLT: We are not closing, and we have zero interest in adding to the long at $89.00.",
     [NONE, f"ADD/ADD{U}"]),
    ("long", "$TLT: We are not trimming, and neither are we adding to the long at $89.00.", [NONE, f"ADD/ADD{U}"]),
    ("long", "$TLT: We are not closing, and we are going short at $88.00.", [NONE, f"OPEN/OPEN{U}"]),
    ("short", "$TLT: Not trimming the short but adding to it at $88.00.", [f"ADD/ADD{U}"]),
    ("short", "$TLT: We are not covering, and we are adding to the short at $88.00.", [NONE, f"ADD/ADD{U}"]),
]


@pytest.mark.parametrize("context, text, expected", RULE_1_HELD, ids=[t for _c, t, _e in RULE_1_HELD])
def test_an_opening_or_addition_beside_a_negated_exit_is_held(context, text, expected):
    assert read(text, context) == expected


def test_an_addition_on_another_market_of_the_sentence_is_held_too():
    for text in ("We are not closing $TLT, and we are not adding to $ZQX at $41.30.",
                 "We are not closing $TLT, and we are not considering adding to $ZQX at $41.30.",
                 "We are not closing $TLT, and we are adding to $ZQX at $41.30."):
        it = _interpreter("long")
        it.ingest(_post("9002", 0, "We are now long $ZQX at $41.20. Stop: $39.80. Target: $45.00."))
        out = it.interpret(_post("9001", 1, text))
        assert [(c.asset, c.message_class.value, c.ambiguities) for c in out.classifications] == [
            ("TLT", "COMMENTARY", []), ("ZQX", "ADD", [NEGATION_UNCLEAR])], text


# NOTHING IS RELEASED (2): a stop change, reduction or close that removing the negated exit released is held
# when it is not plainly the publisher's own.
RULE_2_HELD = [
    # a negator word anywhere in its words, wherever the exit patterns would look
    ("long", "$TLT: We are not closing, and we would never consider lowering the stop to $85.00.",
     [NONE, f"MODIFY/MODIFY{U}"]),
    ("long", "$TLT: We are not closing, and we would never consider raising the stop to $87.00.",
     [NONE, f"MODIFY/MODIFY{U}"]),
    ("short", "$TLT: We are not covering, and we would never consider lowering the stop to $90.50.",
     [NONE, f"MODIFY/MODIFY{U}"]),
    ("long", "$TLT: We are not trimming, and we are in no way closing the long.", [NONE, f"CLOSE/CLOSE{U}"]),
    ("long", "$TLT: We are not closing, and nobody is raising the stop to $87.00.", [NONE, f"MODIFY/MODIFY{U}"]),
    # ... also after its verb, and left in the negated clause beside the verb it releases
    ("long", "$TLT: Not trimming, closing the long, not the short.", [NONE, f"CLOSE/CLOSE{U}"]),
    ("long", "$TLT: We are not closing, shifting our stop to $87.25, not $87.75.", [NONE, f"MODIFY/MODIFY{U}"]),
    ("long", "$TLT: Not trimming but closing the long, not the short.", [f"CLOSE/CLOSE{U}"]),
    # a subject that is not the publisher (its own, else the negated exit's)
    ("long", "$TLT: Dealers are not trimming, raising stops to $87.00.", [NONE, f"MODIFY/MODIFY{U}"]),
    ("short", "$TLT: Dealers are not trimming, lowering stops to $90.50.", [NONE, f"MODIFY/MODIFY{U}"]),
    # other words before its verb: an unread negation holds instead of acting
    ("long", "$TLT: We are not trimming, and we have zero intention of closing the long.", [NONE, f"CLOSE/CLOSE{U}"]),
    ("long", "$TLT: We are not trimming, but we are definitely closing the long.", [NONE, f"CLOSE/CLOSE{U}"]),
    ("short", "$TLT: We are not trimming, and we are in no way covering the short.", [NONE, f"CLOSE/CLOSE{U}"]),
    # a "?" in its sentence
    ("long", "$TLT: We are not closing, raising our stop to $87.00?", [NONE, f"MODIFY/MODIFY{U}"]),
    # it continues the negated clause
    ("long", "$TLT: Not closing, and raising the stop to $87.00.", [NONE, f"MODIFY/MODIFY{U}"]),
    ("long", "$TLT: We are not closing, or raising the stop to $87.00.", [NONE, f"MODIFY/MODIFY{U}"]),
    # an exit at a price of its own (the order would go at the quote, not at the publisher's level)
    ("long", "$TLT: Not exiting at $88.50, exiting at $89.00 instead.", [NONE, f"CLOSE/CLOSE{U}"]),
    ("long", "$TLT: We are not exiting the long, just selling half at $88.50.", [NONE, f"REDUCE/REDUCE{U}"]),
    # one negation across the clause split: a trailing "or" / "nor" with other words before the verb
    ("long", "$TLT: We are not trimming nor, frankly, closing the whole long.", [NONE, f"CLOSE/CLOSE{U}"]),
    ("long", "$TLT: We are not trimming, or more precisely closing the whole long.", [NONE, f"CLOSE/CLOSE{U}"]),
    ("long", "$TLT: Not trimming, or for that matter closing the whole long.", [NONE, f"CLOSE/CLOSE{U}"]),
    ("long", "$TLT: Not trimming here or at $89.00, closing the whole long.", [NONE, f"CLOSE/CLOSE{U}"]),
]


@pytest.mark.parametrize("context, text, expected", RULE_2_HELD, ids=[t for _c, t, _e in RULE_2_HELD])
def test_a_released_stop_change_or_exit_not_plainly_the_publishers_is_held(context, text, expected):
    assert read(text, context) == expected


# The review's round 2, H1: a released gerund that is the SUBJECT of a statement (a finite verb or modal follows its
# verb phrase in its clause) is a judgement, not an instruction: held. The review's forms, each with an invented word.
JUDGED_HELD = [
    ("long", "$TLT: We are not trimming, selling half here is a qux error.", [NONE, f"REDUCE/REDUCE{U}"]),
    ("long", "$TLT: We are not trimming, selling half can wait for qux.", [NONE, f"REDUCE/REDUCE{U}"]),
    ("long", "$TLT: We are not trimming, closing the long here is what the qux crowd does.", [NONE, f"CLOSE/CLOSE{U}"]),
    ("long", "$TLT: We are not trimming, raising the stop to $87.25 is premature for qux.", [NONE, f"MODIFY/MODIFY{U}"]),
    ("long", "$TLT: We are not trimming. Selling half here is a qux error.", [NONE, f"REDUCE/REDUCE{U}"]),
    ("long", "$TLT: Not trimming but selling half here is a qux error.", [f"REDUCE/REDUCE{U}"]),
    ("long", "$TLT: We are not trimming, selling half here's a qux error.", [NONE, f"REDUCE/REDUCE{U}"]),
    ("long", "$TLT: We are not trimming, selling half here means qux.", [NONE, f"REDUCE/REDUCE{U}"]),
    ("long", "$TLT: We are not closing. Raising the stop to $87.25 seems qux.", [NONE, f"MODIFY/MODIFY{U}"]),
    ("short", "$TLT: We are not covering, lowering the stop to $90.25 looks qux.", [NONE, f"MODIFY/MODIFY{U}"]),
]


@pytest.mark.parametrize("context, text, expected", JUDGED_HELD, ids=[t for _c, t, _e in JUDGED_HELD])
def test_a_released_gerund_that_is_the_subject_of_a_judgement_is_held(context, text, expected):
    assert read(text, context) == expected


# The review's round 2, H2: a serial list under one negator ("none of these"). A later clause beginning "or" / "nor"
# reaches back to the negated exit: every clause between them, and that clause, is held. Without such an "or" the
# clause is read (c545), and "or rather" is a correction, read too.
SERIAL_LIST = [
    ("long", "$TLT: We are not trimming, selling half, or closing the long for qux.",
     [NONE, f"REDUCE/REDUCE{U}", f"CLOSE/CLOSE{U}"]),
    ("long", "$TLT: We are not trimming, selling half, nor closing the long for qux.", [NONE, f"REDUCE/REDUCE{U}", NONE]),
    ("long", "$TLT: We are not trimming, raising our stop, or closing the long for qux.",
     [NONE, f"MODIFY/MODIFY{U}", f"CLOSE/CLOSE{U}"]),
    ("short", "$TLT: We are not trimming, covering half, or covering the rest for qux.",
     [NONE, f"REDUCE/REDUCE{U}", f"CLOSE/CLOSE{U}"]),
    ("long", "$TLT: Not adding, not trimming, closing the long.", [NONE, "CLOSE/CLOSE"]),            # c545: read
    ("long", "$TLT: We are not trimming, or rather closing the whole long.", [NONE, "CLOSE/CLOSE"]),  # read
]


@pytest.mark.parametrize("context, text, expected", SERIAL_LIST, ids=[t for _c, t, _e in SERIAL_LIST])
def test_a_serial_list_under_one_negator_is_held(context, text, expected):
    assert read(text, context) == expected


# The review's round 2, H3: a position-summary post takes a negated exit into its summary; the sentence rule still
# sees it, so the addition beside it (same sentence, or a later one on the same market) is held.
SUMMARY_H3 = [
    "Current positions:\nLong $TLT (entry 88.50)\nWe are not closing our $TLT long, adding to our $TLT long at $88.50 for qux.",
    "Current positions:\nLong $TLT (entry 88.50)\nWe are not closing $TLT. Adding to our $TLT long at $88.50 for qux.",
]


@pytest.mark.parametrize("text", SUMMARY_H3)
def test_a_negated_exit_taken_into_a_summary_still_holds_the_addition(text):
    assert read(text) == [f"ADD/ADD{U}", "POSITION_SUMMARY/NO_TRADE"]


@pytest.mark.parametrize("text", [
    "Current positions:\nLong $TLT (entry 88.50)\nWe are not closing any of these.",
    "Current positions:\nLong $TLT (entry 88.50)\nLong $SPY (entry 600.00)",
    "Current positions:\nLong $TLT (entry 88.50)\nClosing our $TLT long here.",
])
def test_an_ordinary_summary_post_reads_as_before(text):
    out = _interpreter("long").interpret(_post("9001", 1, text))
    with negated_exit_rule_off():
        before = _interpreter("long").interpret(_post("9001", 1, text))
    if "not closing" in text:   # the negated line joins the summary (it was a close before): nothing else differs
        assert [c.message_class.value for c in out.classifications] == ["POSITION_SUMMARY"]
    else:
        assert out.model_dump() == before.model_dump()


def test_the_mixed_sentence_moves_the_stop_alone():
    out = _interpreter("long").interpret(_post("9001", 1, "$TLT: We are not closing, raising our stop to $87.00."))
    actions = [a for a in group_linked_actions(out).actions if a.action.value != "NO_TRADE"]
    assert [(a.action.value, a.stop_price, a.atomic_group, a.ambiguities) for a in actions] == [
        ("MODIFY", "87.00", None, [])]


# ----------------------------------------------------------------------------- 3. held, with a reason

HELD = [
    # a double negation
    ("$TLT: We are not not closing.", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: We cannot not be closing here.", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: We can't not close here.", [f"CLOSE/CLOSE{U}"]),
    # "why not"
    ("$TLT: Why not close here.", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: Why not be closing here.", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: Why not take profits here?", [f"CLOSE/CLOSE{U}"]),
    # a double negation with words between: a negator, at most two words, then "not"
    ("$TLT: No reason not to be closing here.", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: There is no reason not to be closing the long here.", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: No reason not to close here.", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: There's no way we're not closing here.", [f"CLOSE/CLOSE{U}"]),
    # a negated judgement about the market's close, with no market subject
    ("$TLT: Not closing at the highs today.", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: We are not closing above $90.00 today.", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: There is no closing above $90.00 for now.", [f"CLOSE/CLOSE{U}"]),
    # a negated question
    ("$TLT: Are we not closing the long?", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: Aren't we closing the long here?", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: Shouldn't we be taking profits?", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: Why aren't we closing?", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: Why don't we close here?", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: Shouldn't we sell half here?", [f"REDUCE/REDUCE{U}"]),
    ("$TLT: Why are we not taking profits?", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: Are we really not closing the long?", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: Are we not closing the long?!", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: (Are we not closing the long?)", [f"CLOSE/CLOSE{U}"]),
    ('$TLT: "Are we not closing the long?"', [f"CLOSE/CLOSE{U}"]),
    ("$TLT: Why don't we close the long here?", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: Why not take profits?", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: We can't not get out of the long here.", [f"CLOSE/CLOSE{U}"]),
    # never dropped silently: no verb is left, but a condition or an unnegated action word is
    ("$TLT: If $TLT breaks $86.00 we are not closing.", [f"CONDITIONAL/CLOSE{U}"]),
    ("$TLT: Should it hold $86.00, we do not plan to exit.", [f"CONDITIONAL/CLOSE{U}"]),
    ("If $TLT does not hold $86.00 we are not closing, we are adding.", [f"CONDITIONAL/CLOSE{U}"]),
    ("$TLT: Rather than closing, we are adding at $88.50.", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: Not trimming, but neither are we adding at $89.00.", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: We are not closing, and we refuse to be adding at $89.00.", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: Dealers are not trimming but raising their stop to $87.00.", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: Haven't we closed the long?", [f"EXIT_ANNOUNCEMENT/CLOSE{U}"]),
    ("$TLT: Didn't we get stopped out?", [f"RETROSPECTIVE/CLOSE{U}"]),
    # the sentence rule: a negated or continuing partner of a negated exit is not released from its group
    ("$TLT: We are not trimming, or adding to the long at $89.00.", [NONE, f"ADD/ADD{U}"]),
    ("$TLT: Not trimming and adding to the long at $89.00.", [NONE, f"ADD/ADD{U}"]),
    ("$TLT: We are not trimming, and adding to the long at $89.00.", [NONE, f"ADD/ADD{U}"]),
    ("$TLT: We are not closing, and we are not adding to the long at $89.00.", [NONE, f"ADD/ADD{U}"]),
    ("$TLT: We are not adding to the long at $89.00, and we are not closing.", [f"ADD/ADD{U}", NONE]),
    ("$TLT: We are not closing, and we won't be raising the stop to $87.00.", [NONE, f"MODIFY/MODIFY{U}"]),
    ("$TLT: We are not adding to the long, or trimming it.", [f"ADD/ADD{U}", NONE]),
    ("$TLT: Not closing, or going short at $88.00.", [NONE, f"OPEN/OPEN{U}"]),
]


@pytest.mark.parametrize("text, expected", HELD, ids=[t for t, _e in HELD])
def test_an_unclear_negation_is_held_with_its_reason(text, expected):
    assert read(text) == expected
    assert all(a.endswith(U) for a in trading(text) if a.startswith(("CLOSE:CURRENT", "REDUCE:CURRENT", "ADD:", "OPEN:",
                                                                     "MODIFY:")))


# The bare verb after "why not" / "-n't we" without the position, a time or a price after it is commentary,
# as on main: rhetorical or about something else, it must not block the idea.
@pytest.mark.parametrize("text", ["$TLT: Why don't we cover the CPI print first.",
                                  "$TLT: Can't we get out of this range already?",
                                  "$TLT: Why not sell calls against it?"])
def test_a_rhetorical_bare_verb_is_commentary(text):
    assert read(text) == [NONE]


def test_a_third_partys_negated_cover_beside_the_publishers_stop_change_is_held_in_the_short():
    """I51: the clause reads no lexicon verb but the negated cover; the publisher's "we lower our stop" is
    an action word, so the clause is held, not dropped as commentary (main covered the short)."""
    assert read("$TLT: Shorts are not covering, and we lower our stop to $90.00.", "short") == [f"CLOSE/CLOSE{U}"]
    assert read("$TLT: Shorts are not covering but adding at $88.50.", "short") == [f"CLOSE/CLOSE{U}"]


# ----------------------------------------------------------------------------- 4. nothing else

UNCHANGED = [
    # genuine exits, including negators that govern something else
    ("$TLT: Closing our long here.", ["CLOSE/CLOSE"]),
    ("$TLT: We are closing the long.", ["CLOSE/CLOSE"]),
    ("$TLT: Not just closing, we are reversing to short.", ["CLOSE/CLOSE[NO_OPEN_IDEA_IN_CONTEXT]"]),
    ("$TLT: We are not just closing the long but going short.", ["CLOSE/CLOSE"]),
    ("$TLT: Thesis no longer valid we exited at $87.00.", ["EXIT_ANNOUNCEMENT/CLOSE"]),
    ("$TLT: Not our day stopped out at $86.00.", ["RETROSPECTIVE/CLOSE"]),
    ("$TLT: Can't fight the tape closing the long here.", ["CLOSE/CLOSE"]),
    ("$TLT: Not much upside left taking profits.", ["CLOSE/CLOSE"]),
    ("$TLT: No, closing the long.", ["CLOSE/CLOSE"]),
    ("$TLT: Not today, closing tomorrow.", ["CLOSE/CLOSE"]),
    ("$TLT: Why not, closing the long here.", ["CLOSE/CLOSE"]),
    ("$TLT: Closing the long, not the short.", ["CLOSE/CLOSE"]),
    ("$TLT: Closing half here, not all.", ["REDUCE/REDUCE"]),
    ("$TLT: Closing now, not tomorrow.", ["CLOSE/CLOSE"]),
    ("$TLT: Taking profits on half here, the rest not yet.", ["REDUCE/REDUCE"]),
    ("$TLT: Not a close above $90.00, so we are closing the long.", ["CLOSE/CLOSE"]),
    # a negated exit beside a real exit: the real one is read, which is the reading main already had
    ("$TLT: Not trimming but closing the whole long.", ["CLOSE/CLOSE"]),
    ("$TLT: We are not exiting yet but closing the long now.", ["CLOSE/CLOSE"]),
    # questions in general, a negation after the verb, the market's own close: not read here
    ("$TLT: Closing the long here, any questions?", ["CLOSE/CLOSE"]),
    ("$TLT: Are we closing the long here?", ["CLOSE/CLOSE"]),
    ("$TLT: Closing? Not yet.", ["CLOSE/CLOSE", NONE]),
    ("$TLT: Not a close above $90.00 yet.", [NONE]),
    ("$TLT: $TLT is closing above $90.00.", ["CLOSE/CLOSE"]),
    # commentary and cancellations as before
    ("$TLT: No plans to close the long.", [NONE]),
    ("$TLT: We are not selling.", [NONE]),
    ("$TLT: We did not take profits.", [NONE]),
    ("$TLT: We are no longer looking to exit.", ["CANCEL/NO_TRADE"]),
    # negated stop changes, openings and additions, third parties, past tense: as before
    ("$TLT: We are not moving our stop.", [NONE]),
    ("$TLT: Not raising the stop but closing the long.", [NONE]),
    ("$TLT: We won't be raising the stop to $87.00.", ["MODIFY/MODIFY"]),
    ("$TLT: We are not going long at $88.50.", ["OPEN/OPEN[EXISTING_OPEN_IDEA_SAME_SIDE_IN_CONTEXT]"]),
    ("$TLT: We are not adding to the long at $89.00.", ["ADD/ADD"]),
    ("$TLT: Not adding here closing instead.", ["ADD/ADD"]),
    ("$TLT: Exiting rather than adding to the long.", ["ADD/ADD"]),
    ("$TLT: Dealers are closing their longs.", ["CLOSE/CLOSE"]),
    ("$TLT: We sold our $TLT long.", [NONE]),
    # "covered" is main's past-tense close: a reported close (reconciled, no order), on main as here
    ("$TLT: Why not sell covered calls against it?", ["RETROSPECTIVE/CLOSE"]),
    # "not only / not merely ... but also": main reads the stop change alone (its lexicon reads it first)
    ("$TLT: We are not only closing half but also raising the stop to $87.00.", ["MODIFY/MODIFY"]),
    ("$TLT: We are not merely closing half but also raising the stop to $87.00.", ["MODIFY/MODIFY"]),
    ("$TLT: Not only closing half, but also raising the stop to $87.00.", ["REDUCE/REDUCE", "MODIFY/MODIFY"]),
    # a bare "No" or "Not" at a line's end does not reach the next line's exit
    ("$TLT: Should we trim? No\nClosing the long at $88.50.", [NONE, NONE, "CLOSE/CLOSE"]),
    ("$TLT: Should we trim? Not\nClosing the long at $88.50.", [NONE, NONE, "CLOSE/CLOSE"]),
    ("$TLT: Should we trim? No\r\nClosing the long at $88.50.", [NONE, NONE, "CLOSE/CLOSE"]),
]


@pytest.mark.parametrize("text, expected", UNCHANGED, ids=[t for t, _e in UNCHANGED])
def test_everything_else_reads_as_before(text, expected):
    assert read(text) == expected


def test_a_lexicon_extension_close_verb_is_read_by_the_rule_too():
    lexicon = LexiconExtension(close_present=[r"\bflattening\b"])
    assert read("We are flattening $TLT.", lexicon=lexicon) == ["CLOSE/CLOSE"]
    assert read("We are not flattening $TLT.", lexicon=lexicon) == [NONE]


def test_a_lexicon_extension_reduce_verb_is_read_by_the_rule_too():
    lexicon = LexiconExtension(reduce_present=[r"\bpeeling off\b"])
    assert read("$TLT: We are peeling off half here.", lexicon=lexicon) == ["REDUCE/REDUCE"]
    assert read("$TLT: We are not peeling off half here.", lexicon=lexicon) == [NONE]
    # beside a real exit the plain one is read; beside an addition the addition is held
    assert read("$TLT: Not peeling off half, closing the whole long.", lexicon=lexicon) == [NONE, "CLOSE/CLOSE"]
    assert read("$TLT: Not peeling off half but adding to the long at $89.00.", lexicon=lexicon) == [f"ADD/ADD{U}"]


def test_the_rule_is_the_same_with_the_hold_switch_on():
    for text in ("We are not closing our $TLT long.", "$TLT: We are not trimming, or adding to the long at $89.00.",
                 "$TLT: We are not closing, raising our stop to $87.00."):
        assert read(text, hold_possibly_not_own_entries=True) == read(text)
    # the released addition is held by the sentence rule, with the switch on or off
    assert read("$TLT: Not trimming but adding to the long at $89.00.", hold_possibly_not_own_entries=True) == [
        f"ADD/ADD{U}"]


def test_a_summary_posts_negated_line_joins_the_summary():
    text = "Current positions:\nLong $TLT (entry 88.50)\nWe are not closing any of these."
    assert read(text) == ["POSITION_SUMMARY/NO_TRADE"]


# ----------------------------------------------------------------------------- the publisher's book

def _book_after(texts: list[str]) -> TklInterpreter:
    it = _interpreter("long")
    for i, text in enumerate(texts, start=1):
        it.ingest(_post(f"91{i:02d}", i, text))
    return it


@pytest.mark.parametrize("text", ["We are not closing our $TLT long.", "$TLT: We have not been stopped out.",
                                  "$TLT: We cannot not be closing here.", "$TLT: Haven't we closed the long?",
                                  "$TLT: Not closing, or going short at $88.00."])
def test_a_negated_or_held_exit_leaves_the_publishers_book_as_it_was(text):
    it = _book_after([text])
    assert [(i.side.value, i.closed_at) for i in it.context.ideas.values()] == [("LONG", None)]
    later = it.interpret(_post("9199", 30, "$TLT: Closing our long here."))
    assert [(c.message_class.value, c.idea_reference, c.ambiguities) for c in later.classifications] == [
        ("CLOSE", "9000:a1", [])]


def test_a_held_past_tense_negation_reports_no_exit_of_a_bot_held_lot():
    ctx = PointInTimeContext()
    ctx.ideas["o:a1"] = IdeaView(idea_id="o:a1", source_id="o", asset="TLT", side=PositionSide.LONG,
                                 opened_at=T0, closed_at=T0 + timedelta(minutes=1))
    held = {"o:a1": ConfirmedIdea(side=PositionSide.LONG, quantity=2, status="OPEN", single_contract=True)}
    it = TklInterpreter(context=ctx, confirmed_positions=lambda: held)
    for text, lots in (("$TLT: Didn't we get stopped out?", []), ("$TLT: We got stopped out.", [("a1", "o:a1")])):
        post = _post("9300", 5, text)
        assert it.reported_held_lots(post, it.interpret(post), held) == lots, text


# ----------------------------------------------------------------------------- the runtime service (mock mode)

FLAT, HELD_LONG, HELD_STOP = [], ["TLT +2"], ["TLT SELL 2 STOP 86.00"]


@pytest.mark.parametrize("context, negated, plain", [
    ("long", "We are not closing our $TLT long.", "We are closing our $TLT long."),
    ("long", "$TLT: We aren't exiting the long.", "$TLT: We are exiting the long."),
    ("long", "$TLT: Not taking profits here.", "$TLT: Taking profits here."),
    ("long", "$TLT: We are not selling half here.", "$TLT: We are selling half here."),
    ("long", "$TLT: We have not closed the long.", "$TLT: We have closed the long."),
    ("short", "$TLT: We are not covering the short.", "$TLT: We are covering the short."),
], ids=["present", "contraction", "taking-profits", "half", "past", "short"])
def test_runtime_a_negated_close_sends_nothing_and_the_plain_one_still_closes(context, negated, plain):
    held_position = ["TLT -2"] if context == "short" else HELD_LONG
    neg = run_sequence([negated], follow=None, context=context)[1]
    assert neg["orders"] == [] and neg["stop_changes"] == []
    assert neg["position"] == held_position and neg["stops"] == run_sequence([], follow=None, context=context)[0]["stops"]
    assert [(a["action"], a["status"]) for a in neg["actions"]] == [("NO_TRADE", "NO_TRADE")]
    done = run_sequence([plain], follow=None, context=context)[1]
    assert len(done["orders"]) == 1 and [a["status"] for a in done["actions"]] == ["EXECUTED"]
    if "half" in plain:
        assert done["position"] == ["TLT +1"]
    else:
        assert done["position"] == FLAT and done["stops"] == []


def test_runtime_an_unclear_negation_is_held_and_sends_nothing():
    step = run_sequence(["$TLT: We cannot not be closing here."], follow=None)[1]
    assert step["orders"] == [] and step["position"] == HELD_LONG and step["stops"] == HELD_STOP
    assert step["actions"] == [{"action": "CLOSE", "status": "HOLD", "reasons": ["SOURCE_AMBIGUITIES", NEGATION_UNCLEAR]}]


def test_runtime_the_mixed_sentence_moves_the_stop_and_keeps_the_position():
    step = run_sequence(["$TLT: We are not closing, raising our stop to $87.00."], follow=None)[1]
    assert step["orders"] == [] and step["stop_changes"] == ["STOP 86.00->87.00"]
    assert step["position"] == HELD_LONG and step["stops"] == ["TLT SELL 2 STOP 87.00"]


def test_runtime_a_negated_partner_is_held_not_released():
    step = run_sequence(["$TLT: We are not closing, and we are not adding to the long at $88.50."], follow=None)[1]
    assert step["orders"] == [] and step["position"] == HELD_LONG and step["stops"] == HELD_STOP
    assert [(a["action"], a["status"], a["reasons"]) for a in step["actions"]] == [
        ("NO_TRADE", "NO_TRADE", ["COMMENTARY_OR_SUMMARY"]), ("ADD", "HOLD", ["SOURCE_AMBIGUITIES", NEGATION_UNCLEAR])]


def test_runtime_after_a_negated_close_the_real_close_sells_the_position():
    steps = run_sequence(["We are not closing our $TLT long.", "$TLT: Closing our long here."], follow=None)
    assert steps[1]["orders"] == [] and steps[1]["position"] == HELD_LONG
    assert len(steps[2]["orders"]) == 1 and steps[2]["position"] == FLAT and steps[2]["stops"] == []


def test_runtime_with_follow_confirmed_positions_a_negated_close_after_a_late_close_sends_nothing():
    """The late-close exercise's finding: after a held close of the idea, "We are not closing our $TLT
    long." sold the bot's remaining position with the switch on. It is no instruction now."""
    held_close = {"text": "$TLT: Closing our long here.", "halt": True}
    for follow in (None, True):
        steps = run_sequence([held_close, "We are not closing our $TLT long."], follow=follow)
        assert steps[2]["orders"] == [] and steps[2]["position"] == HELD_LONG
        assert [(a["action"], a["status"]) for a in steps[2]["actions"]] == [("NO_TRADE", "NO_TRADE")]


# LATER SENTENCES OF THE POST: the gateway works through a post's actions in order, so main's false close of a
# market made every later action on that idea fail. An action of a later sentence on that market is a partner
# too: an opening or addition is held, a stop change or exit is read only when plainly the publisher's own
# (and a hypothetical, "would be a mistake", is not).
LATER_SENTENCE = [
    ("long", "$TLT: We are not closing. Real money is adding to longs at $88.50.", [NONE, f"ADD/ADD{U}"]),
    ("long", "$TLT: We are not closing. Doubling down here at $88.50 would be reckless.", [NONE, f"ADD/ADD{U}"]),
    ("long", "$TLT: Not closing. Adding here at $88.50 is what the crowd does.", [NONE, f"ADD/ADD{U}"]),
    ("short", "$TLT: We are not covering. Real money is adding to shorts at $88.50.", [NONE, f"ADD/ADD{U}"]),
    ("long", "$TLT: We are not closing. Adding to our long at $88.50.", [NONE, f"ADD/ADD{U}"]),
    ("short", "$TLT: We are not covering. Adding to the short at $88.50.", [NONE, f"ADD/ADD{U}"]),
    ("long", "$TLT: We are not trimming. Adding to the long at $88.50 and raising the stop to $87.00.",
     [NONE, f"ADD/ADD{U}", f"MODIFY/MODIFY{U}"]),
    ("long", "$TLT: We cannot not be closing here. Adding to the long at $89.00.", [f"CLOSE/CLOSE{U}", f"ADD/ADD{U}"]),
    ("long", "$TLT: We are not trimming. Selling half here would be a mistake.", [NONE, f"REDUCE/REDUCE{U}"]),
    ("long", "$TLT: We aren't exiting. Taking profits on half here would be a mistake.", [NONE, f"REDUCE/REDUCE{U}"]),
    ("long", "$TLT: We are not exiting. Exiting half would be a mistake.", [NONE, f"REDUCE/REDUCE{U}"]),
    ("short", "$TLT: We are not covering. Covering half here would be a mistake.", [NONE, f"REDUCE/REDUCE{U}"]),
    ("long", "$TLT: We are not closing. Someone asked whether we are selling half.", [NONE, f"REDUCE/REDUCE{U}"]),
    ("long", "$TLT: We have no plans to be closing. Closing half? No way.", [NONE, f"REDUCE/REDUCE{U}", NONE]),
    ("long", "$TLT: We are not closing at $88.50; we are closing at $89.00.", [NONE, f"CLOSE/CLOSE{U}"]),
    ("long", "$TLT: We are not closing. Lenders are adding at $88.50 and raising stops to $87.00.",
     [NONE, f"MODIFY/MODIFY{U}"]),
    ("long", "$TLT: We are not trimming, selling half here would be a mistake.", [NONE, f"REDUCE/REDUCE{U}"]),
    # read: plainly the publisher's own; and an earlier sentence, which main acted on before the false close
    ("long", "$TLT: Not taking profits yet. Target raised to $96.00.", [NONE, "MODIFY/MODIFY"]),
    ("short", "$TLT: We are not covering the short. Lowering our stop to $90.00.", [NONE, "MODIFY/MODIFY"]),
    ("long", "$TLT: We are not taking profits. New stop $87.00, new target $96.00.", [NONE, "MODIFY/MODIFY", "MODIFY/MODIFY"]),
    ("long", "$TLT: We are not closing. Closing our long here.", [NONE, "CLOSE/CLOSE"]),
    ("long", "$TLT: Raising our stop to $87.00. We are not closing.", ["MODIFY/MODIFY", NONE]),
    ("long", "$TLT: Adding to the long at $89.00. We are not closing.", ["ADD/ADD", NONE]),
    ("long", "$TLT: Not trimming. Raising our stop to $87.00.", [NONE, "MODIFY/MODIFY"]),
    # a later sentence without its own subject takes the negated exit's: here a third party's
    ("long", "$TLT: Dealers are not trimming. Raising stops to $87.00.", [NONE, f"MODIFY/MODIFY{U}"]),
]


@pytest.mark.parametrize("context, text, expected", LATER_SENTENCE, ids=[t for _c, t, _e in LATER_SENTENCE])
def test_a_later_sentence_on_the_same_market_is_a_partner_too(context, text, expected):
    assert read(text, context) == expected


def test_the_tickerless_denial_leaves_mains_own_addition():
    """The review's round 2, T1. A denial that names no market resolves none, so the later addition naming the market
    is not its partner and is read as main reads it: main held its ticker-less false close (ASSET_UNRESOLVED) and
    bought, so nothing new acts. Pinned so that a later change is noticed."""
    text = "We are not closing. Adding to our $TLT long at $88.50 for qux."
    assert read(text) == [NONE, "ADD/ADD"] and trading(text) == ["ADD:CURRENT"]
    with negated_exit_rule_off():
        assert read(text) == ["CLOSE/CLOSE[ASSET_UNRESOLVED]", "ADD/ADD"]
        assert trading(text) == ["CLOSE:CURRENT[ASSET_UNRESOLVED]", "ADD:CURRENT"]
    _before, step = _runtime("long", text)
    assert step["orders"] == ["TLT BUY 2 LMT @88.50"] and step["position"] == ["TLT +4"]   # main's own order


def test_a_later_sentence_on_another_market_is_untouched():
    it = _interpreter("long")
    it.ingest(_post("9002", 0, "We are now long $ZQX at $41.20. Stop: $39.80. Target: $45.00."))
    out = it.interpret(_post("9001", 1, "We are not closing $TLT. Adding to $ZQX at $41.30."))
    assert [(c.asset, c.message_class.value, c.ambiguities) for c in out.classifications] == [
        ("TLT", "COMMENTARY", []), ("ZQX", "ADD", [])]   # main bought it too, after selling the $TLT long


# ----------------------------------------------------------------------------- nothing released: the runtime

ZQX_OPENER = "We are now long $ZQX at $41.20. Stop: $39.80. Target: $45.00."


def _runtime(context: str, text: str) -> tuple[dict, dict]:
    """(the step after the opener(s), the step of ``text``) of the mock service (interpreter_hold_eval:
    gateway, ExecutionCoordinator, SimBroker); context "long+zqx" opens a $ZQX long after the $TLT long."""
    extra = [ZQX_OPENER] if context == "long+zqx" else []
    steps = ev.run_sequence({"id": "t", "context": context.split("+")[0], "posts": [*extra, text]}, hold=False)["steps"]
    return steps[-2], steps[-1]


# Every sentence of the independent review's section 2 (8a1f4ac acted on it, or on its form with the lexicon's
# own verb, where main held it or sold), in the context it names. Each must send nothing and keep the position
# and its stop: no buy, no addition, no stop moved, no sale.
MUST_NOT_ACT = [
    ("long", "$TLT: Dealers are not trimming but adding to longs at $89.00."),
    ("short", "$TLT: Shorts are not covering but adding at $88.50."),
    ("long", "$TLT: Not trimming, but neither are we adding at $89.00."),
    ("long", "$TLT: Not trimming, but neither are we adding to the long at $89.00."),
    ("long", "$TLT: We are not trimming, and neither are we adding at $89.00."),
    ("long", "$TLT: We are not trimming, and neither are we adding to the long at $89.00."),
    ("long", "$TLT: We are not closing, and we are not considering adding at $89.00."),
    ("long", "$TLT: We are not closing, and we are not considering adding to the long at $89.00."),
    ("long", "$TLT: We are not closing, and we refuse to be adding at $89.00."),
    ("long", "$TLT: We are not closing, and we refuse to be adding to the long at $89.00."),
    ("long", "$TLT: We are not closing, and we have zero interest in adding at $89.00."),
    ("long", "$TLT: We are not closing, and we have zero interest in adding to the long at $89.00."),
    ("long", "$TLT: We are not closing, and we would never consider lowering the stop to $85.00."),
    ("long", "$TLT: We are not closing, and we would never consider raising the stop to $87.00."),
    ("long", "$TLT: We are not trimming, and we are in no way closing the long."),
    ("long+zqx", "We are not closing $TLT, and we are not adding to $ZQX at $41.30."),
    ("long+zqx", "We are not closing $TLT, and we are not considering adding to $ZQX at $41.30."),
    # the same mechanisms in the short context
    ("short", "$TLT: Not trimming the short but adding to it at $88.00."),
    ("short", "$TLT: We are not covering, and we are not considering adding to the short at $88.00."),
    ("short", "$TLT: We are not covering, and we would never consider lowering the stop to $90.50."),
    ("short", "$TLT: We are not trimming, and we are in no way covering the short."),
    ("short", "$TLT: Dealers are not trimming, lowering stops to $90.50."),
    # and the others the rule now holds: main held each (or sold), 8a1f4ac acted
    ("long", "$TLT: We are not closing, and we are adding to the long at $89.00."),
    ("long", "$TLT: We are not trimming, and we have zero intention of closing the long."),
    ("long", "$TLT: We are not trimming nor, frankly, closing the whole long."),
    ("long", "$TLT: We are not closing, and nobody is raising the stop to $87.00."),
    ("long", "$TLT: Not exiting at $88.50, exiting at $89.00 instead."),
    # the review's round 2, H1: a released gerund that is the subject of a judgement
    ("long", "$TLT: We are not trimming, selling half here is a qux error."),
    ("long", "$TLT: We are not trimming, closing the long here is what the qux crowd does."),
    ("long", "$TLT: We are not trimming, raising the stop to $87.25 is premature for qux."),
    ("long", "$TLT: We are not trimming. Selling half here is a qux error."),
    ("short", "$TLT: We are not covering, lowering the stop to $90.25 looks qux."),
    # the review's round 2, H2: a serial list under one negator
    ("long", "$TLT: We are not trimming, selling half, or closing the long for qux."),
    ("long", "$TLT: We are not trimming, selling half, nor closing the long for qux."),
    ("long", "$TLT: We are not trimming, raising our stop, or closing the long for qux."),
    ("short", "$TLT: We are not trimming, covering half, or covering the rest for qux."),
    # the review's round 2, H3: a position-summary post
    ("long", SUMMARY_H3[0]),
    ("long", SUMMARY_H3[1]),
    # a later sentence of the post on the same market
    ("long", "$TLT: We are not closing. Real money is adding to longs at $88.50."),
    ("long", "$TLT: We are not closing. Doubling down here at $88.50 would be reckless."),
    ("long", "$TLT: We are not closing. Adding to our long at $88.50."),
    ("long", "$TLT: We are not trimming. Selling half here would be a mistake."),
    ("long", "$TLT: We are not closing at $88.50; we are closing at $89.00."),
    ("short", "$TLT: We are not covering. Real money is adding to shorts at $88.50."),
    ("short", "$TLT: We are not covering. Covering half here would be a mistake."),
]


@pytest.mark.parametrize("context, text", MUST_NOT_ACT, ids=[t for _c, t in MUST_NOT_ACT])
def test_runtime_nothing_is_released_by_removing_a_negated_exit(context, text):
    before, step = _runtime(context, text)
    assert step["orders"] == [] and step["stop_changes"] == []
    assert step["position"] == before["position"] and step["stops"] == before["stops"]
    assert all(a["status"] in ("HOLD", "NO_TRADE", "RECONCILE") for a in step["actions"]), step["actions"]


@pytest.mark.parametrize("text, orders, position, stops, statuses", [
    # c539, c542, c544, c545: the publisher's stated stop change or exit, read alone
    ("$TLT: We are not closing, raising our stop to $87.00.", [], ["TLT +2"], ["TLT SELL 2 STOP 87.00"],
     [("NO_TRADE", "NO_TRADE"), ("MODIFY", "EXECUTED")]),
    ("$TLT: Rather than closing half, closing the whole long.", ["TLT SELL 2 LMT @87.62 RO"], [], [],
     [("NO_TRADE", "NO_TRADE"), ("CLOSE", "EXECUTED")]),
    ("$TLT: Not stopped out but out of $TLT anyway.", ["TLT SELL 2 LMT @87.62 RO"], [], [], [("CLOSE", "EXECUTED")]),
    ("$TLT: Not adding, not trimming, closing the long.", ["TLT SELL 2 LMT @87.62 RO"], [], [],
     [("NO_TRADE", "NO_TRADE"), ("CLOSE", "EXECUTED")]),
    # c541 is held again, as on main; c543 is held where main sold and 8a1f4ac bought
    ("$TLT: We never closed early before, we are adding to the long at $89.00.", [], ["TLT +2"],
     ["TLT SELL 2 STOP 86.00"], [("NO_TRADE", "NO_TRADE"), ("ADD", "HOLD")]),
    ("$TLT: Not trimming but adding to the long at $89.00.", [], ["TLT +2"], ["TLT SELL 2 STOP 86.00"],
     [("ADD", "HOLD")]),
], ids=["c539", "c542", "c544", "c545", "c541", "c543"])
def test_runtime_the_six_cases_the_review_names(text, orders, position, stops, statuses):
    _before, step = _runtime("long", text)
    assert step["orders"] == orders and step["position"] == position and step["stops"] == stops
    assert [(a["action"], a["status"]) for a in step["actions"]] == statuses
    assert all(NEGATION_UNCLEAR in a["reasons"] for a in step["actions"] if a["status"] == "HOLD")


@pytest.mark.parametrize("context, text", [
    ("long", "If $TLT does not hold $86.00 we are not closing, we are adding."),   # c483
    ("long", "$TLT: Rather than closing, we are adding at $88.50."),               # I37
    ("short", "$TLT: Shorts are not covering, and we lower our stop to $90.00."),  # I51
    ("long", "$TLT: No reason not to be closing here."),
    ("long", "$TLT: Are we not closing the long?!"),
], ids=["c483", "I37", "I51", "no-reason-not-to", "question-mark-and-bang"])
def test_runtime_never_dropped_silently_held_and_nothing_sent(context, text):
    before, step = _runtime(context, text)
    assert step["orders"] == [] and step["stop_changes"] == []
    assert step["position"] == before["position"] and step["stops"] == before["stops"]
    assert [a["status"] for a in step["actions"]] == ["HOLD"] and NEGATION_UNCLEAR in step["reading"][0]
    # the gateway's own reason: the ambiguity, or (c483) the condition it checks first
    assert step["actions"][0]["reasons"][-1] in (NEGATION_UNCLEAR, "CONDITIONAL_TRIGGER_NOT_IMPLEMENTED")


@pytest.mark.parametrize("text", ["$TLT is not closing above $90.00 today.", "$TLT: Not closing, any questions?",
                                  "$TLT: Why don't we cover the CPI print first."])
def test_runtime_the_former_over_holds_are_no_instruction_and_hold_nothing(text):
    before, step = _runtime("long", text)
    assert step["orders"] == [] and step["position"] == before["position"] and step["stops"] == before["stops"]
    assert [(a["action"], a["status"]) for a in step["actions"]] == [("NO_TRADE", "NO_TRADE")]


# ----------------------------------------------------------------------------- the code: bounds, spelling, reports

@pytest.mark.parametrize("text, expected", [
    # the other apostrophe forms (U+2019 is normalised before the grammar; U+02BC and U+2018 are read here)
    ("$TLT: We won\u2019t be closing the long.", [NONE]),
    ("$TLT: We won\u02bct be closing the long.", [NONE]),
    ("$TLT: We won\u2018t be closing the long.", [NONE]),
    ("$TLT: We can\u2019t not close here.", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: We can\u02bct not close here.", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: Why don\u2019t we close here?", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: Why don\u02bct we close here?", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: We don\u02bct plan to exit the long.", [NONE]),
    # the dashes: "or" with a corrective insertion between dashes is unclear, the verb held
    ("$TLT: We are not trimming, or \u2014 better said \u2014 closing the whole long.", [NONE, f"CLOSE/CLOSE{U}"]),
    ("$TLT: We are not trimming, or\u2014better said\u2014closing the whole long.", [NONE, f"CLOSE/CLOSE{U}"]),
    ("$TLT: We are not trimming, or \u2013 better said \u2013 closing the whole long.", [NONE, f"CLOSE/CLOSE{U}"]),
    ("$TLT: We are not trimming, or - better said - closing the whole long.", [NONE, f"CLOSE/CLOSE{U}"]),
    ("$TLT: We are not trimming, or \u2012 better said \u2012 closing the whole long.", [NONE, f"CLOSE/CLOSE{U}"]),
    ("$TLT: Not trimming \u2012 closing the whole long.", ["CLOSE/CLOSE"]),
    ("$TLT: Not trimming or \u2012 closing the whole long.", ["CLOSE/CLOSE"]),   # a dash after "or" joins, as "-"
    ("$TLT: Not trimming or - closing the whole long.", ["CLOSE/CLOSE"]),
    # upper case
    ("$TLT: WE ARE NOT NOT CLOSING.", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: WHY NOT CLOSE HERE.", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: WE ARE NOT CLOSING OUR LONG.", [NONE]),
    ("$TLT: NOT TRIMMING BUT ADDING TO THE LONG AT $89.00.", [f"ADD/ADD{U}"]),
    ("$TLT: WE ARE NOT CLOSING, AND WE ARE ADDING TO THE LONG AT $89.00.", [NONE, f"ADD/ADD{U}"]),
    ("$TLT: WE ARE NOT CLOSING, RAISING OUR STOP TO $87.00.", [NONE, "MODIFY/MODIFY"]),
    # a line break, any kind, ends what a negation can reach
    ("$TLT: Should we trim? No\rClosing the long at $88.50.", [NONE, "CLOSE/CLOSE"]),
    ("$TLT: Should we trim? No\u2028Closing the long at $88.50.", [NONE, "CLOSE/CLOSE"]),
    # a negator farther than the bounded search (200 characters) does not reach the verb: main's reading
    ("$TLT: We are not" + " to be" * 40 + " closing the long.", ["CLOSE/CLOSE"]),
    # nor does an "or" carry it farther: the verb is then not plainly released, and held
    ("$TLT: Not trimming or" + " to be" * 40 + " closing the long.", [f"CLOSE/CLOSE{U}"]),
    ("$TLT: Not trimming or to be closing the long.", [NONE]),
], ids=lambda x: x if isinstance(x, str) and len(x) < 90 else None)
def test_spelling_variants_and_the_bounded_search(text, expected):
    assert read(text) == expected


# 20,000 characters is the longest post SourcePost accepts. Before the bound, a clause with many verbs took
# seconds (every verb searched everything before it with the end-anchored patterns: 2.4 s for the "or" chain
# below on the machine this was written on); each now searches at most 200 characters.
ADVERSARIAL = {
    "or-chain": ("$TLT: Not ", "trimming or ", "closing the long."),
    "verbs-and-fillers": ("$TLT: Not ", "closing to be ", "closing."),
    "fillers": ("$TLT: We are not ", "to be ", "closing the long."),
    "fillers-no-match": ("$TLT: We are not ", "to be ", "x closing the long."),
    "spaces": ("$TLT: Not", " ", "scaling out of qux lot 7."),
    "double-negation": ("$TLT: We can't ", "not ", "close here."),
    "why-not": ("$TLT: Why not ", "to be ", "close here?"),
    "action-words": ("$TLT: Rather than closing, ", "adding ", "at $88.50."),
    "or-gaps": ("$TLT: Not trimming", ", or x", " closing the long."),
}


@pytest.mark.parametrize("name", sorted(ADVERSARIAL))
def test_a_20000_character_adversarial_post_reads_in_bounded_time(name):
    import time
    prefix, unit, suffix = ADVERSARIAL[name]
    body = (prefix + unit * (20000 // len(unit)))[:20000 - len(suffix)]
    text = body + suffix
    assert len(text) == 20000
    it = _interpreter("long")
    best = min(_timed(it, text, time.perf_counter) for _ in range(3))
    assert best < 1.0, f"{name}: {best:.3f}s"


def _timed(it: TklInterpreter, text: str, clock) -> float:
    start = clock()
    it.interpret(_post("9001", 1, text))
    return clock() - start


def test_a_held_negation_shows_its_code_in_the_coverage_report():
    """No report, page or schema keeps a closed list of the interpreter's codes: the gateway holds on
    any ambiguity and the coverage report names the first specific reason, here NEGATION_UNCLEAR."""
    from tradingbot.runtime.coverage import _hold_reason
    _before, step = _runtime("long", "$TLT: We cannot not be closing here.")
    row = {"status": step["actions"][0]["status"], "reasons": step["actions"][0]["reasons"]}
    assert row == {"status": "HOLD", "reasons": ["SOURCE_AMBIGUITIES", NEGATION_UNCLEAR]}
    assert _hold_reason(row) == NEGATION_UNCLEAR


# ----------------------------------------------------------------------------- the book after a negated exit (observe)

# Main read a negated close as the close and closed the idea in the book; the rule keeps it open. The idea gets a
# mark, and the first held same-side opening after it is read as its restatement (no second idea), so the later
# exits refer to the one idea. Sentences of the tests above and of tests/test_confirmed_positions.py only.
DENIAL = "We are not closing our $TLT long."
RESTATED = "We are now long $TLT at $88.50. Stop: $86.50. Target: $95.00."
CLOSE_IT = "$TLT: Closing our long here."
ADD_TO = "$TLT: Adding to our long at $88.50."
HALF = "$TLT: Selling half here."
RAISE_IT = "$TLT: Raising our stop to $87.00."
SEQUENCES = Path(__file__).resolve().parents[1] / "fixtures" / "confirmed_positions" / "sequences_aa7a902.json"


def _reading(it: TklInterpreter, pid: str, minutes: int, text: str, revision: int = 1) -> list[str]:
    post = _post(pid, minutes, text).model_copy(update={"revision": revision})
    return [f"{c.message_class.value}/{c.underlying.value}" + (f"[{','.join(c.ambiguities)}]" if c.ambiguities else "")
            + (f" P:{c.idea_reference}" if c.idea_reference else "") for c in it.ingest(post).classifications]


def _marks(it: TklInterpreter) -> dict[str, tuple[int, int | None]]:
    """The book's marks: idea -> (minute of the negated exit, minute of the restatement or None)."""
    def minute(at):
        return None if at is None else int((at - T0).total_seconds() // 60)
    return {k: (minute(m.kept_at), minute(m.restated_at)) for k, m in it.context.kept_open.items()}


def _ideas(it: TklInterpreter) -> list[str]:
    return sorted(f"{k} {'open' if v.closed_at is None else 'closed'}" for k, v in it.context.ideas.items())


def _job(job_id: str) -> dict:
    return next(j for j in json.loads(SEQUENCES.read_text(encoding="utf-8"))["jobs"] if j["id"] == job_id)


def test_the_mark_lives_from_the_negated_close_to_the_ideas_close():
    it = _interpreter("long")   # 9000:a1, minute 0
    assert _marks(it) == {}
    assert _reading(it, "9101", 1, DENIAL) == [NONE]
    assert _marks(it) == {"9000:a1": (1, None)}   # set: main read this as the close of 9000:a1
    _reading(it, "9102", 2, RAISE_IT)
    _reading(it, "9103", 3, HALF)
    _reading(it, "9104", 4, "$TLT: We are not selling half here.")
    assert _marks(it) == {"9000:a1": (1, None)}   # a stop change, a reduction, a negated reduction leave it
    assert _reading(it, "9105", 5, RESTATED) == ["OPEN/OPEN[EXISTING_OPEN_IDEA_SAME_SIDE_IN_CONTEXT]"]
    assert _marks(it) == {"9000:a1": (1, 5)} and _ideas(it) == ["9000:a1 open"]   # spent; no second idea
    _reading(it, "9106", 6, DENIAL)
    assert _marks(it) == {"9000:a1": (1, 5)}      # a spent mark is never renewed
    assert _reading(it, "9107", 7, CLOSE_IT) == ["CLOSE/CLOSE P:9000:a1"]
    assert _marks(it) == {} and _ideas(it) == ["9000:a1 closed"]   # the idea's close removes it


@pytest.mark.parametrize("denial", [DENIAL, "$TLT: We have not closed the long.", "$TLT: We cannot not be closing here.",
                                    SUMMARY_H3[0]])
def test_after_a_negated_close_the_restated_opening_records_no_idea_and_the_exits_act(denial):
    it = _interpreter("long")
    _reading(it, "9101", 1, denial)
    assert _reading(it, "9102", 2, RESTATED) == ["OPEN/OPEN[EXISTING_OPEN_IDEA_SAME_SIDE_IN_CONTEXT]"]
    assert _ideas(it) == ["9000:a1 open"]
    assert _reading(it, "9103", 3, HALF) == ["REDUCE/REDUCE P:9000:a1"]
    assert _reading(it, "9104", 4, CLOSE_IT) == ["CLOSE/CLOSE P:9000:a1"]


def test_a_spent_mark_reads_a_further_same_side_opening_as_a_new_idea():
    it = _interpreter("long")
    for i, text in enumerate([DENIAL, RESTATED, RESTATED], start=1):
        _reading(it, f"91{i:02d}", i, text)
    assert _ideas(it) == ["9000:a1 open", "9103:a1 open"]   # as main: its two ideas after the false close
    assert _reading(it, "9104", 4, CLOSE_IT) == ["CLOSE/CLOSE[MULTIPLE_OPEN_IDEAS_IN_CONTEXT]"]


@pytest.mark.parametrize("before", [
    [],                                                          # no negated exit at all
    ["We are not closing our $ZQX long."],                       # another market's
    ["$TLT: We are not selling half here."],                     # main read a reduction: the book kept the idea
    ["$TLT: We do not plan to exit the long."],                  # main read an intention, not a close
    ["$TLT: If $TLT breaks $86.00 we are not closing."],         # main read a condition
    [RESTATED, DENIAL],                                          # two ideas open: main's close matched neither
], ids=["none", "other-market", "reduction", "intention", "condition", "two-ideas"])
def test_without_a_negated_close_of_that_one_idea_a_held_opening_records_its_idea(before):
    """The publisher who really holds two ideas on one market and side is read as before: no mark, a held
    same-side opening records its idea, and a later exit is held as MULTIPLE_OPEN_IDEAS_IN_CONTEXT."""
    it = _interpreter("long")
    it.ingest(_post("9100", 0, ZQX_OPENER))
    for i, text in enumerate(before, start=1):
        _reading(it, f"91{i:02d}", i, text)
    assert "9000:a1" not in _marks(it)   # the $ZQX denial marks the $ZQX idea only
    _reading(it, "9150", 50, RESTATED)
    assert "9150:a1 open" in _ideas(it)
    assert _reading(it, "9151", 51, CLOSE_IT) == ["CLOSE/CLOSE[MULTIPLE_OPEN_IDEAS_IN_CONTEXT]"]


def test_the_mark_is_set_after_the_posts_own_readings():
    it = _interpreter("long")
    _reading(it, "9101", 1, f"{RESTATED} {DENIAL}")   # the opening comes first in its post: a second idea
    assert _ideas(it) == ["9000:a1 open", "9101:a1 open"] and _marks(it) == {"9000:a1": (1, None)}
    _reading(it, "9102", 2, RESTATED)                  # two ideas open: not a restatement of the marked one
    assert _ideas(it) == ["9000:a1 open", "9101:a1 open", "9102:a1 open"]


def test_an_opening_published_before_the_negated_close_is_not_its_restatement():
    it = _interpreter("long")
    _reading(it, "9101", 10, DENIAL)
    _reading(it, "9102", 5, RESTATED)   # observed after the denial, published before it
    assert _ideas(it) == ["9000:a1 open", "9102:a1 open"] and _marks(it) == {"9000:a1": (10, None)}


def test_a_revision_neither_sets_nor_spends_the_mark():
    it = _interpreter("long")
    _reading(it, "9101", 1, RAISE_IT)
    _reading(it, "9101", 2, DENIAL, revision=2)     # an edit changes nothing in the book
    assert _marks(it) == {}
    _reading(it, "9102", 3, DENIAL)
    _reading(it, "9103", 4, RAISE_IT)
    _reading(it, "9103", 5, RESTATED, revision=2)   # an edit of another post
    assert _marks(it) == {"9000:a1": (3, None)} and _ideas(it) == ["9000:a1 open"]


def test_an_addition_to_a_restated_idea_is_held_as_with_two_ideas(monkeypatch):
    it = _interpreter("long")
    _reading(it, "9101", 1, DENIAL)
    _reading(it, "9102", 2, RESTATED)
    assert _reading(it, "9103", 3, ADD_TO) == ["ADD/ADD[MULTIPLE_OPEN_IDEAS_IN_CONTEXT]"]
    # exactly the reading without the mark, where the restated opening was a second idea
    from tradingbot import tkl_interpreter as TI
    monkeypatch.setattr(TI, "_kept_open", lambda *args, **kwargs: None)
    it = _interpreter("long")
    _reading(it, "9101", 1, DENIAL)
    _reading(it, "9102", 2, RESTATED)
    assert _ideas(it) == ["9000:a1 open", "9102:a1 open"]
    assert _reading(it, "9103", 3, ADD_TO) == ["ADD/ADD[MULTIPLE_OPEN_IDEAS_IN_CONTEXT]"]


def test_runtime_an_addition_after_a_restatement_buys_nothing():
    steps = run_sequence([DENIAL, RESTATED, ADD_TO, CLOSE_IT], follow=None)
    assert [s["orders"] for s in steps[1:]] == [[], [], [], ["SELL 2 LMT @87.62 RO"]]
    assert steps[3]["actions"] == [{"action": "ADD", "status": "HOLD",
                                    "reasons": ["SOURCE_AMBIGUITIES", "MULTIPLE_OPEN_IDEAS_IN_CONTEXT"]}]
    assert steps[3]["position"] == HELD_LONG and steps[4]["position"] == FLAT
    # without a restatement the addition reads the one open idea, as before this change
    steps = run_sequence([DENIAL, ADD_TO], follow=None)
    assert steps[2]["orders"] == ["BUY 2 LMT @88.50"] and steps[2]["position"] == ["TLT +4"]


# A LATER POST that states an addition, after a denial and with no opening between them, is read and executed:
# the publisher still holds the idea the denial kept open, and a later post's addition to it is an instruction, of
# the same class as the later real close, stop raise and half sale that execute (S05b, S09d, S12). It is a BUY main
# did not send: main held it only because its false close had sold the lot and ended the idea
# (NO_OPEN_IDEA_IN_CONTEXT). In the SAME post, in the same sentence or a later one, the addition is held (rule 1):
# there main's false close was in one group with it, or ended the idea before it. Invented "qux" sentences.
QUX_DENIAL = "$TLT: We are not closing our long for qux."
QUX_ADD = "$TLT: Adding to our long at $88.50 for qux."


def test_runtime_a_later_posts_addition_after_a_denial_buys_into_the_kept_idea():
    steps = run_sequence([QUX_DENIAL, QUX_ADD], follow=None)
    assert steps[1]["reading"] == [NONE] and steps[1]["orders"] == [] and steps[1]["position"] == HELD_LONG
    assert steps[2]["reading"] == ["ADD/ADD P:9000:a1"] and steps[2]["targets"] == ["ADD->9000:a1"]
    assert steps[2]["orders"] == ["BUY 2 LMT @88.50"] and [a["status"] for a in steps[2]["actions"]] == ["EXECUTED"]
    assert steps[2]["position"] == ["TLT +4"] and steps[2]["stops"] == ["TLT SELL 4 STOP 86.00"]   # the opener's stop
    with negated_exit_rule_off():   # main: the false close sold the lot and ended the idea, so the addition was held
        main = run_sequence([QUX_DENIAL, QUX_ADD], follow=None)
    assert main[1]["orders"] == ["SELL 2 LMT @87.62 RO"] and main[2]["orders"] == [] and main[2]["position"] == FLAT
    assert main[2]["actions"] == [{"action": "ADD", "status": "HOLD",
                                   "reasons": ["SOURCE_AMBIGUITIES", "NO_OPEN_IDEA_IN_CONTEXT"]}]


@pytest.mark.parametrize("text", [
    "$TLT: We are not closing our long, adding to our long at $88.50 for qux.",            # the same sentence
    "$TLT: We are not closing our long for qux. Adding to our long at $88.50 for qux.",    # a later sentence
], ids=["same-sentence", "later-sentence"])
def test_runtime_the_same_posts_addition_after_a_denial_is_held(text):
    step = run_sequence([text], follow=None)[1]
    assert step["reading"] == [NONE, f"ADD/ADD{U} P:9000:a1"]
    assert step["orders"] == [] and step["position"] == HELD_LONG and step["stops"] == HELD_STOP
    assert step["actions"][1] == {"action": "ADD", "status": "HOLD", "reasons": ["SOURCE_AMBIGUITIES", NEGATION_UNCLEAR]}


@pytest.mark.parametrize("restart", [False, True])
def test_runtime_s03a_a_held_close_then_the_restatement_then_the_exits_end_flat(restart):
    """S03a: the double negation is held (main sold, then bought the restated opening). The restatement is no new
    idea now, so the half and the rest sell the one lot: flat with the publisher. The mark is stored with the book
    and survives a restart between the held close and the restatement."""
    job = _job("S03a_double_neg_then")
    posts = [p if i != 1 else {"text": p, "restart": restart} for i, p in enumerate(job["posts"])]
    steps = run_sequence(posts, follow=None, context=job["context"])
    assert [s["orders"] for s in steps[1:]] == [[], [], ["SELL 1 LMT @87.62 RO"], ["SELL 1 LMT @87.62 RO"]]
    assert [s["stops"] for s in steps[1:]] == [HELD_STOP, HELD_STOP, ["TLT SELL 1 STOP 86.00"], []]
    assert [s["position"] for s in steps[1:]] == [HELD_LONG, HELD_LONG, ["TLT +1"], FLAT]
    assert steps[-1]["publisher"] == ["9000:a1 LONG closed stop 86.00"]   # the publisher is out too


def test_runtime_s17_the_restatement_is_no_idea_but_its_stop_is_not_applied():
    """S17: a clean denial, the restated opening (stop 86.50), then the market at 86.20. The restatement is held
    and records no idea; its stop is not applied: the bot keeps 2 under the 86.00 stop, where the publisher's
    restated stop was touched (main sold at the false close and was stopped out of the restated lot)."""
    job = _job("S17_held_close_then_reopen_then_stop")
    steps = run_sequence(job["posts"], follow=None, context=job["context"])
    assert [s["orders"] for s in steps[1:]] == [[], [], []] and [s["stop_changes"] for s in steps[1:]] == [[], [], []]
    assert steps[-1]["position"] == HELD_LONG and steps[-1]["stops"] == HELD_STOP
    assert steps[-1]["publisher"] == ["9000:a1 LONG open stop 86.00"]


def test_the_mark_round_trips_through_the_store():
    from tradingbot.runtime.store import context_from_json, context_to_json
    it = _interpreter("long")
    _reading(it, "9101", 1, DENIAL)
    _reading(it, "9102", 2, RESTATED)
    back = context_from_json(context_to_json(it.context))
    assert back.kept_open == it.context.kept_open and _marks(it) == {"9000:a1": (1, 2)}
    stored = json.loads(context_to_json(it.context))
    del stored["f"]["kept_open"]   # a book stored before the mark existed loads with none
    assert context_from_json(json.dumps(stored)).kept_open == {}


def test_a_rule_reading_of_an_ai_backend_post_sets_no_mark():
    class Backend:
        def parse(self, text):
            from tradingbot.event_models import ParsedPost
            return ParsedPost(actions=[])
    ctx = PointInTimeContext()
    ctx.ideas["o:a1"] = IdeaView(idea_id="o:a1", source_id="o", asset="TLT", side=PositionSide.LONG, opened_at=T0)
    it = TklInterpreter(context=ctx, backend=Backend())
    it.ingest(_post("9101", 1, DENIAL))
    assert it.context.kept_open == {}
