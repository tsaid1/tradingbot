"""TKL-aware deterministic signal interpreter with point-in-time context (Sprint 1.2A).

Advisory only. It turns one ``SourcePost`` into zero or more ``TradeAction`` children plus one
``Classification`` per clause. It authorizes nothing: every action goes through ``validator.py``
via the Sprint 1.1 replay coordinator, which also owns sizing and the journal.

Rules
  * A deterministic grammar for the publisher's house style. Tests use synthetic wording only.
  * Present tense authorizes; past tense reconciles; conditions hold; commentary, cancellations
    and position summaries never trade. Tense is decided per clause, not per post.
  * A negated exit of the publisher's own position is no instruction; an unclear negation of an exit
    is held (NEGATED EXITS below).
  * References to existing positions are resolved against a point-in-time view of the publisher's
    book: only posts published at or before the current post are visible, so later messages can
    never leak into earlier decisions.
  * Spot, index and futures levels (S&P 500, gold, natural gas, ...) are recorded as source series
    with no orderable instrument; the gateway holds them. Only an explicitly named ticker becomes
    an instrument.
  * An optional structured-output AI backend may be plugged in, but paid feed content is never
    sent to it unless the caller asserts that usage permission exists.
"""
from __future__ import annotations

import bisect
import html
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
import json
from typing import Callable, Literal, Protocol

from pydantic import Field

from tradingbot.event_models import ParsedPost, PriceBasis, ReplayResult, Timing, TradeAction
from tradingbot.event_replay import PaperEventReplay
from tradingbot.models import Action, AssetClass, Instrument, PositionSide, Quote, StrictModel
from tradingbot.price_roles import ClauseUnit, PriceReading, note_fault, safe_note_fault, safe_read_price_roles
from tradingbot.source_events import SourcePost
from tradingbot.validator import gate_source


# ----------------------------------------------------------------------------- vocabulary

class MessageClass(str, Enum):
    OPEN = "OPEN"
    ADD = "ADD"
    REDUCE = "REDUCE"
    CLOSE = "CLOSE"
    MODIFY = "MODIFY"
    CANCEL = "CANCEL"
    CONDITIONAL = "CONDITIONAL"
    COMMENTARY = "COMMENTARY"
    RETROSPECTIVE = "RETROSPECTIVE"
    POSITION_SUMMARY = "POSITION_SUMMARY"
    # A fresh, past-tense announcement that the publisher has just exited a position the follower
    # still holds. Becomes a CURRENT reduce-only CLOSE/REDUCE candidate for the gateway. Recaps and
    # stop-triggered reports stay RETROSPECTIVE and only reconcile. With follow_confirmed_positions,
    # a past-tense exit that would reach a bot-held lot of an idea the publisher stated closed (R1's
    # and R4's situations) is a report, never this class: it stays RETROSPECTIVE (no order) and the
    # service raises EXIT_REPORTED_POSITION_STILL_HELD (see reported_held_lots).
    EXIT_ANNOUNCEMENT = "EXIT_ANNOUNCEMENT"


class Tense(str, Enum):
    PRESENT = "PRESENT"
    PAST = "PAST"
    FUTURE = "FUTURE"


class PriceRole(str, Enum):
    ENTRY = "ENTRY"
    STOP = "STOP"
    TARGET = "TARGET"
    EXIT = "EXIT"
    TRIGGER = "TRIGGER"
    REFERENCE = "REFERENCE"
    PNL_PERCENT = "PNL_PERCENT"


class PriceMention(StrictModel):
    role: PriceRole
    value: str


class Classification(StrictModel):
    action_id: str
    message_class: MessageClass
    tense: Tense
    underlying: Action = Action.NO_TRADE          # the action a conditional or retrospective refers to
    asset: str | None = None                      # ticker or source-series code
    side: PositionSide | None = None
    prices: list[PriceMention] = Field(default_factory=list)
    close_fraction: str | None = None
    idea_reference: str | None = None
    exit_kind: Literal["announcement", "recap", "stop_triggered"] | None = None
    clause: str
    sentence: int = 0                             # index of the sentence the clause came from
    ambiguities: list[str] = Field(default_factory=list)


class InterpretedPost(StrictModel):
    source_id: str
    post_id: str
    revision: int
    published_at: datetime
    parsed: ParsedPost
    classifications: list[Classification] = Field(default_factory=list)
    backend: Literal["deterministic", "ai"] = "deterministic"
    # Additive and advisory (price_roles.py): what kind of number each price-like number of the post
    # is, decided from its context. Nothing in the trading path (mapping, gateway, coordinator) reads it.
    # INTENDED_ENTRY, CURRENT_MARKET and HISTORICAL_FILL are candidates for confirmation, never an
    # authorization: no order, position, fill reconciliation or anchor price may be created, changed or
    # released on the strength of these readings alone (the limits are in the price_roles docstring).
    price_readings: list[PriceReading] = Field(default_factory=list)


class StructuredBackend(Protocol):
    def parse(self, text: str, image: bytes | None = None) -> ParsedPost: ...


class LexiconExtension(StrictModel):
    """Extra verb and header patterns supplied at runtime, for example from a private, git-ignored
    file that holds a publisher's house phrasings so they never enter the public code. Each entry is
    a regular expression compiled case-insensitively; extension verbs take precedence over the built-in
    verbs of the same class and tense, and extension entry verbs count as explicit entry language.
    Extension close and reduce verbs are read by the NEGATED EXITS rule exactly as the built-in ones."""
    open_present: list[str] = Field(default_factory=list)
    open_past: list[str] = Field(default_factory=list)
    add_present: list[str] = Field(default_factory=list)
    reduce_present: list[str] = Field(default_factory=list)
    close_present: list[str] = Field(default_factory=list)
    close_past: list[str] = Field(default_factory=list)
    modify_present: list[str] = Field(default_factory=list)
    summary_headers: list[str] = Field(default_factory=list)

    @classmethod
    def from_json(cls, path) -> LexiconExtension:
        return cls.model_validate(json.loads(Path(path).read_text(encoding="utf-8")))

    def verb_entries(self) -> list[tuple[re.Pattern[str], MessageClass, Tense]]:
        table = [
            ("open_present", MessageClass.OPEN, Tense.PRESENT), ("open_past", MessageClass.OPEN, Tense.PAST),
            ("add_present", MessageClass.ADD, Tense.PRESENT), ("reduce_present", MessageClass.REDUCE, Tense.PRESENT),
            ("close_present", MessageClass.CLOSE, Tense.PRESENT), ("close_past", MessageClass.CLOSE, Tense.PAST),
            ("modify_present", MessageClass.MODIFY, Tense.PRESENT),
        ]
        return [(_r(pattern), cls, tense) for name, cls, tense in table for pattern in getattr(self, name)]


# ----------------------------------------------------------------------------- lexicon

def _r(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


KNOWN_ETFS = frozenset(
    "TLT SPY QQQ GLD SLV IWM USO UNG HYG LQD TBT TMF GDX GDXJ DIA XLE XLF XLK SQQQ TQQQ VXX UVXY "
    "EEM FXI KRE SMH ARKK IEF SHY BITO IBIT".split()
)
# Source series that are never orderable as such. Longest names first so "s&p 500" wins over "s&p".
SERIES: list[tuple[str, str]] = [
    ("s&p 500", "SPX"), ("s&p500", "SPX"), ("the s&p", "SPX"), ("s&p", "SPX"), ("spx", "SPX"),
    ("nasdaq 100", "NDX"), ("nasdaq", "NDX"), ("ndx", "NDX"), ("dow jones", "DJI"), ("the dow", "DJI"),
    ("dow", "DJI"), ("russell 2000", "RTY"), ("russell", "RTY"), ("natural gas", "NATGAS"),
    ("nat gas", "NATGAS"), ("natgas", "NATGAS"), ("crude oil", "WTI"), ("wti", "WTI"), ("brent", "BRENT"),
    ("oil", "WTI"), ("gold", "GOLD"), ("silver", "SILVER"), ("copper", "COPPER"), ("bitcoin", "BTC"),
    ("btc", "BTC"), ("ethereum", "ETH"), ("10-year yield", "US10Y"), ("10-year", "US10Y"),
    ("10 year", "US10Y"), ("treasury yields", "US10Y"), ("vix", "VIX"), ("dollar index", "DXY"),
    ("dxy", "DXY"), ("us dollar", "DXY"),
]
SERIES_RES = [(re.compile(r"(?<![\w$])" + re.escape(name) + r"(?!\w)", re.IGNORECASE), code) for name, code in SERIES]
SERIES_ALT = "|".join(re.escape(name) for name, _ in SERIES)
TICKER_RE = re.compile(r"\$([A-Z]{1,5})\b")
BARE_ETF_RE = re.compile(r"(?<![\w$])(" + "|".join(sorted(KNOWN_ETFS)) + r")(?!\w)")
ASSET_TOKEN = rf"(?:\$?(?-i:[A-Z]{{1,5}})\b|{SERIES_ALT})"
# A dollar sign before "natgas", in any case ("$NATGAS", "$natgas", "$NatGas"), names natural gas exactly
# as the bare name does. Natural gas only, the defect the owner queued: the eligible names are this
# explicit list, never derived from SERIES, so a series added later is not enabled by it, and every other
# series after a dollar sign ("$SILVER", "$BITCOIN", "$NASDAQ", ...) keeps main's reading (no market).
# Every eligible name is longer than the five capitals TICKER_RE reads, so no dollar-sign ticker changes.
# The name must be the whole token: no word character or dollar sign before the dollar sign, no word
# character after the name ("$NATGASX", "$NATGAS2" and "x$NATGAS" name nothing). Only the market reading
# uses it (_series_named): the price guard in _prices and the verb phrases (ASSET_TOKEN) are unchanged.
CASHTAG_SERIES_NAMES = frozenset({"natgas"})
CASHTAG_SERIES_RES = [re.compile(r"(?<![\w$])\$" + re.escape(name) + r"(?!\w)", re.IGNORECASE)
                      if name in CASHTAG_SERIES_NAMES else None for name, _ in SERIES]
# A dollar sign before a word that starts with a letter (the whole run of word characters), and the
# words of that form TICKER_RE reads (one to five capitals). Used only by _unread_dollar_word.
_DOLLAR_WORD_RE = re.compile(r"\$([A-Za-z]\w*)")
_TICKER_WORD_RE = re.compile(r"[A-Z]{1,5}")

FRACTIONS: list[tuple[re.Pattern[str], str]] = [
    (_r(r"\b(?:one[- ]|a )?half\b"), "0.5"),
    (_r(r"\b(?:one[- ]|a )third\b"), "0.333333"),
    (_r(r"\btwo[- ]thirds\b"), "0.666667"),
    (_r(r"\b(?:one[- ]|a )quarter\b"), "0.25"),
    (_r(r"\bthree[- ]quarters\b"), "0.75"),
]
PCT_OF_RE = _r(r"(\d{1,3})\s?%\s+of\b")
PARTIAL_RE = _r(r"\b(?:partial|some|part of|portion)\b")

# Verb lexicon: first match decides the base class and tense. Order matters.
NEGATED_MODIFY_RE = _r(r"\b(?:not|never|no longer) (?:shifting|moving|raising|lowering|changing|adjusting|trailing|touching)\b")
CANCEL_RE = _r(r"\b(?:cancel(?:l)?(?:ing|ed)?|no longer (?:looking|planning|intending) to|scrapping|scrapped|"
               r"withdrawing|withdrawn|calling off|called off|abandon(?:ing|ed)|shelving)\b")
VERBS: list[tuple[re.Pattern[str], MessageClass, Tense]] = [
    (_r(r"\bwe (?:have |had )?(?:raised|moved|lowered|tightened|trailed|adjusted) (?:our |the )?(?:stop|target)"),
     MessageClass.MODIFY, Tense.PAST),
    (_r(r"\b(?:raising|moving|lowering|tightening|trailing|adjusting|lifting|shifting) (?:our |the )?(?:\$?(?-i:[A-Z]{1,5}) )?"
        r"(?:stop|target|stop[- ]loss|take[- ]profit)|"
        r"\b(?:stop|target|stop[- ]loss)(?: is| has been)? (?:now )?(?:raised|moved|lowered|tightened|set|adjusted|trailed)"
        r"(?: up| down)? to\b|\bnew (?:stop|target)\b|\b(?:stop|target) (?:is )?now (?:at )?\$?\d"),
     MessageClass.MODIFY, Tense.PRESENT),
    (_r(r"\b(?:took|taken|booked|locked in) (?:partial |some )?profits?\b|\btrimmed\b|"
        r"\bsold (?:half|a third|one third|a quarter|two thirds|\d+%)|\breduced (?:our|the)\b"),
     MessageClass.REDUCE, Tense.PAST),
    (_r(r"\b(?:taking (?:partial |some )?profits?|booking (?:partial |some )?profits?|trimming|reducing|"
        r"scaling out|lightening up|selling (?:half|a third|one third|a quarter|two thirds|\d+%)|"
        r"closing (?:half|a third|one third|two thirds|a quarter|\d+% of)|"
        r"exiting (?:half|a third|one third|two thirds|a quarter|\d+% of))\b"),
     MessageClass.REDUCE, Tense.PRESENT),
    (_r(r"\b(?:added (?:to|more)|we added|doubled(?: down)?|increased our)\b"), MessageClass.ADD, Tense.PAST),
    (_r(r"\b(?:adding (?:to|more|here|a second|another)|doubling(?: down)?|increasing (?:our|the)|scaling into|"
        r"adding (?:a |an )?(?:second|third|new) tranche)\b"), MessageClass.ADD, Tense.PRESENT),
    (_r(r"\b(?:(?:have |has |had |were |was |got )?(?:closed(?: out)?|exited|stopped out|covered)|"
        r"took full profits|we are out of)\b"), MessageClass.CLOSE, Tense.PAST),
    (_r(rf"\b(?:closing(?: out)?|exiting|covering|taking full profits|cutting (?:our |the )?(?:position|losses)|"
        rf"closing the (?:rest|remaining|remainder|entire|full)|out of {ASSET_TOKEN}|"
        rf"cutting (?:our |the )?(?:{ASSET_TOKEN} )?(?:long|short|position)(?: loose)?)\b"), MessageClass.CLOSE, Tense.PRESENT),
    (_r(r"\b(?:we (?:went|got) (?:long|short)|we entered|we bought|we shorted|entered (?:a |an )?(?:new )?(?:long|short)|"
        r"opened (?:a |an )?(?:new )?(?:long|short)|initiated (?:a |an )?(?:new )?(?:long|short)|we initiated|"
        r"we are (?:long|short) [^.]{0,40}?\bfrom\b)"),
     MessageClass.OPEN, Tense.PAST),
    (_r(r"\b(?:we are now (?:long|short)|now (?:long|short)|going (?:long|short)|"
        r"entering (?:a |an )?(?:new )?(?:long|short)|opening (?:a |an )?(?:new )?(?:long|short)|"
        r"initiating (?:a |an )?(?:new )?(?:long|short)|we are buying|we are shorting|"
        rf"buying {ASSET_TOKEN}|shorting {ASSET_TOKEN}|new (?:long|short)(?: position)?\b|"
        r"(?:taking|opening|starting|initiating|entering) (?:a |an |some )?(?:small |new |partial )?(?:long|short)s?(?: positions?)?\b|"
        rf"(?:long|short) {ASSET_TOKEN}[^.]{{0,30}}?\b(?:at|@)\b)"),
     MessageClass.OPEN, Tense.PRESENT),
]
INFINITIVE_RE = _r(r"\b(?:will|would|we'll|plan to|intend to|look(?:ing)? to) (?:look to )?"
                   r"(?P<verb>exit|close|cover|add|buy|sell|go long|go short|short|take profits|re-enter|stop out)\b")
INFINITIVE_ACTION = {
    "exit": Action.CLOSE, "close": Action.CLOSE, "cover": Action.CLOSE, "stop out": Action.CLOSE,
    "add": Action.ADD, "buy": Action.OPEN, "go long": Action.OPEN, "sell": Action.CLOSE, "short": Action.OPEN,
    "go short": Action.OPEN, "take profits": Action.REDUCE, "re-enter": Action.OPEN,
}
CONDITIONAL_RE = _r(r"\b(?:if|should|once|unless|provided that|as long as|in the event)\b|"
                    r"\bon (?:a |any )?(?:break|close|move|daily close|confirmed break)\b")
COMMENTARY_RE = _r(r"\b(?:remain|remains|remaining (?:long|short)|still (?:long|short)|continue to|expect|expecting|"
                   r"could|may|might|likely|watching|looking for|eyeing|no change|our view|we think|we believe|"
                   r"would not be surprised|setting up|setup)\b")
SUMMARY_RE = _r(r"^\s*(?:current|open|our|active) positions?\b|\bposition (?:summary|update)\b|"
                r"\bportfolio (?:update|summary)\b|^\s*positions?\s*:")
SUMMARY_LINE_RE = _r(r"^\s*(?:\d+[.)]\s*|[-•*]\s*)?(?:long|short)\s+\$?[A-Za-z&0-9 .]{1,30}?\s*(?:\(|-|–|:|from|entry|@|at)\s*\$?\d")
STRONG_OPEN_RE = _r(r"\b(?:we are now (?:long|short)|now (?:long|short)|going (?:long|short)|"
                    r"(?:taking|opening|starting|initiating|entering) (?:a |an |some )?(?:small |new |partial )?(?:long|short)s?\b|"
                    r"entering (?:a |an )?(?:new )?(?:long|short)|opening (?:a |an )?(?:new )?(?:long|short)|"
                    r"initiating (?:a |an )?(?:new )?(?:long|short)|we are buying|we are shorting|"
                    rf"buying {ASSET_TOKEN}|shorting {ASSET_TOKEN}|new (?:long|short)(?: position)?\b)")
STOP_TRIGGERED_RE = _r(r"\b(?:stopped out|stop(?:[- ]loss)? (?:was|got|has been|is|were) (?:hit|triggered|taken out|run|elected)|"
                       r"hit our stop|our stop (?:was )?(?:hit|triggered)|got stopped|triggered our stop|stop triggered|"
                       r"stopped us out|took us out)\b")
RECAP_RE = _r(r"\b(?:yesterday|last (?:week|month|year|session|night)|earlier (?:today|this (?:week|month|year))|"
              r"this (?:week|month|year)|on (?:monday|tuesday|wednesday|thursday|friday)|"
              r"in (?:january|february|march|april|may|june|july|august|september|october|november|december)|"
              r"\d+ (?:days?|weeks?|months?) ago|recap|review|summary|times|average|so far|year[- ]to[- ]date|ytd|"
              r"track record|results?|performance)\b")
# A stop reported as triggered is a past exit too; it must never read as commentary.
_close_past_index = next(i for i, (_rx, cls, tense) in enumerate(VERBS)
                         if cls == MessageClass.CLOSE and tense == Tense.PAST)
VERBS.insert(_close_past_index, (STOP_TRIGGERED_RE, MessageClass.CLOSE, Tense.PAST))
# HOLD-ON-AMBIGUITY CANDIDATE FOR ENTRIES ONLY (TklInterpreter(hold_possibly_not_own_entries=True); OFF
# by default, and OFF nothing below is called). The detection is the one of the parked full rule set
# (branch fix/interpreter-negated-actions, 36ae1fd), copied unchanged; what differs is the consequence.
# There a detected verb was DROPPED (and a later verb tried); here the base reading is KEPT exactly as it
# is and, ONLY WHEN THE READING CREATES OR INCREASES EXPOSURE (its underlying action is OPEN or ADD:
# a current opening or addition, a past-tense one, and a conditional or infinitive one such as "we do
# not plan to add"), the clause gets the ambiguity POSSIBLY_NOT_OWN_ACTION, which the gateway's existing
# rule turns into HOLD SOURCE_AMBIGUITIES (validator._gate_action, step 2). A reading whose underlying
# action is REDUCE, CLOSE, MODIFY or anything else never gets the code, whatever the detection says:
# exits and stop changes behave exactly as without the switch (a held exit orphans the position; see the
# independent review of the broad candidate). No fallback to a later verb, no new reading, no sentence
# marker. Only the verb the base reading used is checked (the detection runs on every OPEN / ADD /
# REDUCE / CLOSE verb, so that a third-party subject detected on an exit is still carried to the rest
# of its sentence), and only the code's placement is restricted. A sentence whose FIRST verb is an exit
# but which also states an addition is read as the exit and is therefore untouched, unless that exit is
# negated: the NEGATED EXITS rule below (always on) then reads "Not trimming but adding to the long" as the
# addition, which this detection checks like any other. The detected constructions (the parked branch's
# wording, "rejected" there):
#   1. Governing negation: directly before the verb group, a negator (not, n't, never, neither, nor,
#      cannot, no longer, no plan(s) to), optionally followed by one comma-delimited insertion of at
#      most five words ("not, as some think, closing"), or the inversion "never would/will/do/did/
#      could/can we/I"; then only NEGATION_FILLERS words. Or "no" directly before the matched words.
#      "not just / only / merely / simply X" means X and more and is not a negation.
#   2. The verb directly after "without", "rather than", "instead of" or "far from" (fillers between).
#   3. A question: the clause, after an optional "$TICKER:" prefix, begins with an interrogative
#      auxiliary followed by "we" or "I" ("are we", "should we", "did I") or with "is it time to",
#      and ends with "?". An announcement followed by a question mark keeps its reading.
#   4. A plainly non-position object directly after the verb: an optional determiner (its, their,
#      his, her, our, the), an optional modifier from a short list (bond, policy, rate, ...), then a
#      noun of _NON_POSITION_OBJECT_RE ("reducing its balance sheet", "trimming their forecasts").
#   5. A money-flow idiom: a stated subject other than we / I, then rotating / flowing / pouring
#      directly before "out of X" ("money is rotating out of TECH"; not "Rotating out of $TLT").
#   6. A third-party actor as the grammatical subject: the head noun of the subject is in
#      THIRD_PARTY_ACTORS, the subject has no "our" / "my" and no preposition (after, into, like, ...),
#      and the verb group follows it. Later subject-less clauses of the same sentence that came from
#      the conjunction split are rejected too ("funds are closing longs and covering shorts").
#   7. Other people's positions: a crowd word (many, plenty of, a lot of, lots of, trapped, late)
#      before "longs" / "shorts", with no "our" / "my" in that phrase, as the subject of the verb or as
#      the noun phrase right after it ("stopped out plenty of late shorts").
#   8. The market's own close: the whole subject is a market (a $TICKER, a known ETF, a series name,
#      bonds, stocks, equities, yields, the market, markets; any case, article included), the verb is
#      an ACTIVE close (not passive, not "closed out" / "closing out"), and directly after it (an
#      optional "the day / session / week" first) comes a direction: up, down, higher, lower, flat,
#      unchanged, green, red, in the green / red, at / near the (its, session, new, record) highs /
#      lows, with an optional size before it ("15 points higher", "1% lower"). Not when the clause
#      states a trade result ("for a gain", "for +6%", "+6% gain"). A time or session word alone is
#      not a market close.
# Plus a negated infinitive ("we do not plan to exit") and, for a subject-less clause split from a
# sentence whose explicit third-party subject was detected, the carried actor.
_PHRASE_BREAK_RE = _r(r"[,;:()]|\s-\s|\b(?:and|but|so|then|while|as|because|whereas)\b")
_RELATIVE_RE = _r(r"\b(?:that|which|who|whom|where|when|whether|if|once|unless)\b")
NEGATION_FILLERS = ("yet", "currently", "really", "actually", "even", "been", "being", "be", "to",
                    "going", "planning", "looking", "about", "ready", "willing", "on", "in any hurry",
                    "in a hurry", "in any rush", "in a rush", "went", "go", "got", "getting", "get")
_FILLER_ALT = "|".join(re.escape(w).replace(r"\ ", r"\s+") for w in NEGATION_FILLERS)
_INSERTION = r"(?:\s*,\s*(?:[\w'$.%+-]+\s+){0,4}[\w'$.%+-]+\s*,)?"   # ", as some think,"
_INVERSION = r"\bnever\s+(?:would|will|do|did|could|can)\s+(?:we|i)\b"
NEGATION_RE = _r(rf"(?:(?:(?:\b(?:not|never|neither|nor|cannot|no longer|no plans? to)|n't){_INSERTION}|{_INVERSION})"
                 rf"(?:\s+(?:{_FILLER_ALT}))*|\bno)\s+$")
_NOT_INSTEAD_RE = _r(rf"\b(?:without|rather than|instead of|far from)(?:\s+(?:{_FILLER_ALT}))*\s+$")
_QUESTION_RE = _r(r"^\s*(?:\$[A-Z]{1,5}\s*:\s*)?(?:(?:are|is|am|was|were|do|does|did|should|shall|will|would|"
                  r"can|could|have|has|had|must)\s+(?:we|i)\b|is it time to\b).*\?\s*$")
THIRD_PARTY_ACTORS = frozenset({
    "traders", "funds", "banks", "bank", "dealers", "buyers", "sellers", "investors", "retail", "bulls", "bears",
    "crowd", "others", "everyone", "everybody", "speculators", "specs", "institutions", "participants", "managers",
    "ctas", "pensions", "officials", "fed", "treasury", "exchange"})
_PREPOSITIONS = frozenset({"after", "into", "before", "ahead", "like", "as", "with", "for", "by", "at", "on", "from",
                           "since", "despite", "against", "behind", "unlike", "amid", "following", "than", "of",
                           "in", "to", "about", "over", "under", "per", "via"})
_POSSESSIVES = frozenset({"our", "my"})
_SUBJECT_TAIL = frozenset({"is", "are", "was", "were", "has", "have", "had", "been", "being", "be", "'s", "'re", "'ve",
                           "now", "also", "already", "still", "just", "reportedly", "all", "went", "got", "go",
                           "keep", "keeps", "kept"})
_FIRST_PERSON = frozenset({"we", "i"})
_GERUND_RE = re.compile(r"^[a-z]{3,}ing$", re.IGNORECASE)
_CROWD_RE = _r(r"\b(?:many|plenty of|a lot of|lots of|trapped|late)\b(?:(?!\b(?:our|my)\b)[^,.;:!?])*?\b(?:longs|shorts)\b")
_PASSIVE_AUX = frozenset({"is", "are", "was", "were", "been", "'s", "'re"})
_MARKET_SUBJECT_RE = re.compile(rf"^(?i:the\s+)?(?:\$[A-Z]{{1,5}}|{'|'.join(sorted(KNOWN_ETFS))}|"
                                rf"(?i:{SERIES_ALT}|bonds|stocks|equities|yields|market|markets))$")
_CLOSE_WORD_RE = _r(r"\bclos(?:ed|ing|es)\b")
_SIZE = r"(?:[+-]?\d+(?:\.\d+)?\s?%|\d+(?:\.\d+)?\s+points?)"
_DIRECTION_RE = _r(rf"^\s*(?:the\s+(?:day|session|week)\s+)?(?:{_SIZE}\s+)?(?:up|down|higher|lower|flat|unchanged|"
                   rf"green|red|in\s+the\s+(?:green|red)|(?:at|near)\s+(?:(?:the|its|session|new|record)\s+){{1,2}}"
                   rf"(?:highs?|lows?))\b")
_TRADE_RESULT_RE = _r(r"\bfor\s+(?:a\s+|an\s+)?(?:small\s+|nice\s+|big\s+)?(?:[+-]?\d+(?:\.\d+)?\s?%\s+)?"
                      r"(?:gain|loss|profit)\b|\bfor\s+[+-]?\d+(?:\.\d+)?\s?%|[+-]?\d+(?:\.\d+)?\s?%\s+(?:gain|loss|profit)\b")
_FLOW_IDIOM_RE = _r(r"\b(?:rotat\w*|flow\w*|pour\w*)\s*$")
_NON_POSITION_OBJECT_RE = _r(r"^\s*(?:(?:its|their|his|her|our|the)\s+)?"
                             r"(?:(?:bond|asset|policy|interest|growth|earnings|inflation|price|rate|tax|government)\s+)?"
                             r"(?:prices?|rates?|taxes|"
                             r"spending|deficits?|costs?|forecasts?|estimates?|guidance|expectations?|"
                             r"balance sheet|purchases|debt|tariffs?|headcount)\b")
_AUTHOR_CHECKED = frozenset({MessageClass.OPEN, MessageClass.ADD, MessageClass.REDUCE, MessageClass.CLOSE})


def _phrase_before(text: str, start: int) -> str:
    """The words of ``text`` before ``start`` back to the nearest phrase break."""
    head = text[:start]
    breaks = list(_PHRASE_BREAK_RE.finditer(head))
    return head[breaks[-1].end():] if breaks else head


def _is_negated(text: str, start: int) -> bool:
    """A negator governs the verb starting at ``start`` (see NEGATION_RE)."""
    return NEGATION_RE.search(text[:start]) is not None


def _subject(phrase: str) -> tuple[list[str], list[str]]:
    """(subject words as written, trailing auxiliary words in lower case) of the phrase before a verb."""
    relative = list(_RELATIVE_RE.finditer(phrase))
    phrase = phrase[relative[-1].end():] if relative else phrase
    words = re.findall(r"[\w$&]+|'(?:s|re|ve)\b", phrase)
    tail: list[str] = []
    while words and (words[-1].lower() in _SUBJECT_TAIL or _GERUND_RE.match(words[-1])):
        tail.insert(0, words.pop().lower())   # "we are rotating": the subject is "we"
    return words, tail


def _not_own_action(text: str, m: re.Match[str], *, carried_actor: bool = False) -> str | None:
    """The construction (see the comment above) that shows the verb matched at ``m`` is not the
    publisher's own action, or None: the base reading stands."""
    lead = re.match(r"(?:have|has|had|were|was|got)\s+", m.group(0), re.IGNORECASE)
    verb_start = m.start() + (lead.end() if lead else 0)   # "$TLT was closed": "was" belongs to the subject
    if _is_negated(text, verb_start):
        return "negation"
    if _NOT_INSTEAD_RE.search(text[:verb_start]):
        return "instead"
    if _QUESTION_RE.match(text):
        return "question"
    after = text[m.end():]
    if _NON_POSITION_OBJECT_RE.match(after):
        return "object"
    phrase = _phrase_before(text, verb_start)
    words, tail = _subject(phrase)
    lower = [w.lower() for w in words]
    if carried_actor and not words:
        return "carried_actor"          # "funds are closing longs and covering shorts"
    if lower and lower[-1] in _FIRST_PERSON:
        return None
    if lower and _FLOW_IDIOM_RE.search(phrase) and m.group(0).lower().startswith("out of"):
        return "flow"                   # "money is rotating out of TECH"
    if lower and lower[-1] in THIRD_PARTY_ACTORS and not _POSSESSIVES.intersection(lower) \
            and not _PREPOSITIONS.intersection(lower):
        return "actor"                  # "hedge funds are covering"; not "our funds", "after the Fed"
    if (_CROWD_RE.search(" ".join(words)) and not _POSSESSIVES.intersection(lower)) or _CROWD_RE.match(after.strip()):
        return "crowd"                  # "many shorts were stopped out"; not "many of our shorts"
    verb = m.group(0).lower()
    passive = bool(tail) and tail[-1] in _PASSIVE_AUX and verb.endswith("closed")
    if _CLOSE_WORD_RE.search(verb) and not passive and not re.search(r"\bout\b", verb) \
            and _MARKET_SUBJECT_RE.match(" ".join(words)) and _DIRECTION_RE.match(after) \
            and not _TRADE_RESULT_RE.search(text):
        return "market"                 # "$TLT is closing at the highs", "bonds closed 1% lower"
    return None


# NEGATED EXITS (always on; no switch). A NEGATED EXIT OF THE PUBLISHER'S OWN POSITION IS NO INSTRUCTION.
# Only a clause whose verb main reads (the first lexicon match) is a CLOSE or REDUCE verb, present or past
# (the stop-triggered close and extension verbs of those classes included), or whose only reading is an
# exit infinitive ("plan to exit"), is touched; every other clause reads exactly as before.
#   CLEAR: a negator governs the exit verb (_EXIT_NEGATION_RE: the negators of NEGATION_RE above, the same
#      contractions written without the apostrophe, "no intention of", "no way we're", "don't expect us
#      to", "nowhere near"; then only NEGATION_FILLERS words), or "without / rather than / instead of /
#      far from" stands directly before it. The negation also covers a verb that "or" or "nor" joins to a
#      negated verb of the clause ("not adding or trimming"; "but" ends it), and the first verb of a clause
#      that begins with "or" / "nor" after a negated clause of the same sentence ("We are not adding, or
#      trimming"). The clause is then read as if every negated verb were not there: the verb main would
#      choose among the rest ("Not trimming but adding" is the addition), or NO INSTRUCTION (COMMENTARY).
#      NEVER DROPPED SILENTLY: when no verb is left but the clause still holds a condition ("If $TLT breaks
#      86 we are not closing") or an action word no negation governs ("Rather than closing, we are adding
#      at 88.50"; "Shorts are not covering, and we lower our stop"), the exit is held, not commentary.
#      A clean negation is no instruction in a sentence with a "?" too ("Not closing, any questions?", "We
#      are not closing?"): only the negated question forms below are held. So is a negated close of the
#      market's level whose subject is the market ("$TLT is not closing above 90 today": a ticker, a
#      series, the market, price, it).
#   UNCLEAR (HELD, NEGATION_UNCLEAR; never acted on, never dropped silently, and the publisher's book is
#      left as it was): a double negation ("not not closing", "can't not close", "no reason not to be
#      closing": a negator and at most two words before "not"), "why not (close)", a negated question
#      ("aren't we closing", the inversion "are we not closing", "why are we not taking profits"), and a
#      negated close of the market's level or direction with no market subject ("Not closing at the highs
#      today"). The bare verb after a double negation, "why not" or "-n't we" is read as that held exit too
#      when the position, a time or a price follows it ("why not take profits here?"); otherwise it stays
#      commentary ("Why don't we cover the CPI print first", "Can't we get out of this range").
#   NOTHING IS RELEASED BY REMOVING A NEGATED EXIT (the sentence rule, decided by mechanism: would main,
#      which read the negated exit, have acted on this action?). Main read the clause as the exit, and a
#      current action of the same sentence and market formed one atomic group with that false exit, which
#      the gateway held or executed only as a whole. So, in a sentence where an exit was negated (read
#      without it, or held), with NEGATION_UNCLEAR:
#      (1) EVERY opening or addition is held: the clause's own other verb ("Not trimming but adding" is a
#          held addition) and every OPEN or ADD clause of the sentence, whatever its subject, its own
#          wording or its market ("We are not closing, and we are adding at 89" is held, as on main);
#      (2) a stop change, reduction, close or exit announcement that the removal released (the clause's own
#          other verb, or a clause of the same sentence and market) is read only when it is plainly the
#          publisher's own: no negator word anywhere in its words (_ANY_NEGATOR_RE, not only the forms the
#          exit patterns read), its subject the publisher (its own, else the negated exit's; none in the
#          house headline style), only connectives, "we are" and commas before its verb (_PLAIN_WORDS: a
#          closed list of what may stand there, so an unread negation such as "we have zero intention of"
#          holds rather than acts), no "?" in its sentence, it does not continue the negated clause
#          ("..., or raising the stop"; "Not trimming and raising the stop"), and, for a close or a
#          reduction, no price of its own ("Not exiting at 88.50, exiting at 89.00 instead": the exit order
#          would go at the quote, not at the publisher's level). Otherwise it is held. So "We are not
#          closing, raising our stop to 87" moves the stop and "Not adding, not trimming, closing the long"
#          sells, while "..., and we would never consider lowering the stop" is held.
#      (1) and (2) also apply to an action of a LATER sentence of the post on the same market: the gateway
#      processes a post's actions in order, so main's false close made every later action of the post on
#      that idea fail ("We are not closing. Real money is adding to longs at 88.50" is held; "We are not
#      trimming. Selling half here would be a mistake" is held: (2) also holds a released action whose
#      words state a hypothetical: would, could, might, may; and one whose verb phrase is followed in its clause
#      by a finite verb or modal, _JUDGEMENT_AFTER_RE: "We are not trimming, selling half here is a mistake",
#      the gerund being the subject of a judgement). An earlier sentence is untouched: main acted
#      on it before the false close ("Raising our stop to 87. We are not closing." moves the stop).
#      One negation also reaches across the clause split: a verb that a trailing "or" / "nor" of the
#      negated clause before it governs ("We are not trimming nor, frankly, | closing the long"); and a serial
#      list under one negator: when a later clause of the sentence begins "or" / "nor", every clause from the
#      negated exit to that one is held ("We are not trimming, selling half, or closing the long": none of
#      these; "Not adding, not trimming, closing the long" has no such "or" and is read). A negated exit that a
#      position-summary post takes into its summary still counts for this rule ("Current positions: ... We are
#      not closing our long, adding to our long" holds the addition).
#   BOUNDS AND SPELLING: every end-anchored pattern searches at most the last _HEAD_CAP (200) characters
#      before the verb, from a word's start and never across a line break (_head), so a post of any length
#      reads in time linear in its length; an "or" carries a negation over at most as many characters. The
#      apostrophe may be ', U+02BC or U+2018 (U+2019 is normalised before the grammar); a dash of any kind
#      between spaces is a joining word; letter case never matters.
#   THE BOOK AFTER A NEGATED EXIT (observe; PointInTimeContext.kept_open). Main read a negated close as the
#      close and closed that idea in the book; the rule keeps it open, so a restated opening that followed
#      ("We are not closing" then "We are now long $TLT at ...", held as a duplicate) became a second idea and
#      every later exit was held as MULTIPLE_OPEN_IDEAS_IN_CONTEXT. So an idea gets a MARK when a negated exit
#      (read without it, or held) of an eligible first revision is one main read as the close, present or past,
#      of that one open idea (_kept_open): main closed it, the rule kept it open. While the mark is unspent,
#      the first CURRENT opening on the same market and side that is held with
#      EXISTING_OPEN_IDEA_SAME_SIDE_IN_CONTEXT, while that idea is the only open one there, is read as its
#      restatement and records no new idea; that spends the mark. Later exits and stop changes then refer to
#      the one idea; an ADDITION to a restated idea is read as with two ideas (MULTIPLE_OPEN_IDEAS_IN_CONTEXT,
#      held), so nothing buys into the first lot because of the restatement. The mark is set after the
#      post's own readings (an opening of the same post is never one), is removed when the idea closes in
#      the book, and is neither set, spent nor removed by a revision or an ineligible post (observe ignores
#      them). A later reduction, stop change or negated exit leaves it as it is; a spent mark is never renewed.
#      It is stored with the book (an older build ignores the field) and survives a restart. Without a mark,
#      a held same-side opening records its idea exactly as before.
# Not read here (unchanged): negated openings, additions and stop changes outside NEGATED_MODIFY_RE, a
# negation after the verb ("Closing? Not yet."), questions in general, third parties, past tense in general.
NEGATION_UNCLEAR = "NEGATION_UNCLEAR"
_EXIT_CLASSES = frozenset({MessageClass.CLOSE, MessageClass.REDUCE})
_EXIT_ACTIONS = frozenset({Action.CLOSE, Action.REDUCE})
_ENTRY_CLASSES = frozenset({MessageClass.OPEN, MessageClass.ADD})
_RELEASABLE_CLASSES = frozenset({MessageClass.MODIFY, MessageClass.REDUCE, MessageClass.CLOSE,
                                 MessageClass.EXIT_ANNOUNCEMENT})
_HEAD_CAP = 200   # characters every end-anchored pattern searches before a verb (_head)
_LINE_BREAK_RE = re.compile(r"[\n\r\v\f\x85\u2028\u2029]")
# The apostrophe, and the two other forms _normalise leaves (it maps U+2019 already): U+02BC, U+2018.
_APOS = "['\u02bc\u2018]"
_APOS_RE = re.compile(_APOS)
_NT = f"n{_APOS}t"
_UNAPOSTROPHED = r"\b(?:aren|isn|wasn|weren|don|doesn|didn|won|wouldn|can|couldn|shouldn|haven|hasn|hadn)t"
_EXIT_NEGATOR = rf"(?:\b(?:not|never|neither|nor|cannot|no longer|no plans? to)|{_NT}|{_UNAPOSTROPHED})"
_EXIT_NEGATOR_PHRASE = (rf"\bno (?:intentions?|plans?|desire|interest|reason|need|rush|hurry|appetite)(?: whatsoever)? "
                        rf"(?:of|to|in|for)|\bno way (?:we|i)(?:{_APOS}re|{_APOS}ll|{_APOS}m| are| will| am)?|"
                        rf"\b(?:do{_NT}|do not|does{_NT}|does not) expect (?:us|me) to|\bnowhere near")
_EXIT_NEGATION_RE = _r(rf"(?:(?:{_EXIT_NEGATOR}{_INSERTION}|{_INVERSION}|{_EXIT_NEGATOR_PHRASE})"
                       rf"(?:\s+(?:{_FILLER_ALT}))*(?:\s+[a-z]{{3,}}ing\s*,?\s+(?:or|nor))?|\bno)\s+$")
# A double negation: a negator, at most two words (no punctuation, no joining word, no gerund), then "not"
# ("not not closing", "can't not close", "no reason not to be closing", "no way we're not closing").
_DOUBLE_NEGATOR = rf"(?:{_EXIT_NEGATOR}|\bno)(?:\s+(?!(?:or|nor|and|but)\b)[^\s,.;:!?()\"]+(?<!ing)){{0,2}}"
_DOUBLE_NEGATION_RE = _r(rf"{_DOUBLE_NEGATOR}\s+not(?:\s+(?:{_FILLER_ALT}))*\s+$")
_WHY_NOT_RE = _r(rf"\bwhy\s+not(?:\s+(?:{_FILLER_ALT}))*\s+$")
_NEGATIVE_QUESTION_RE = _r(rf"(?:{_NT}|{_UNAPOSTROPHED})\s+(?:we|i)(?:\s+(?:{_FILLER_ALT}))*\s+$")
# The interrogative inversion: "are we not closing", "why are we really not taking profits".
_QUESTION_INVERSION_RE = _r(rf"\b(?:are|is|am|was|were|do|does|did|should|shall|will|would|can|could|have|has|"
                            rf"had|must)\s+(?:we|i)(?:\s+(?:{_FILLER_ALT}))*\s+not(?:\s+(?:{_FILLER_ALT}))*\s+$")
_MARKET_CLOSE_AFTER_RE = _r(r"^\s*(?:the\s+(?:day|session|week|month|year)\s+)?(?:(?:sharply|slightly|well|firmly)\s+)?"
                            r"(?:above|below|under|over|beneath|higher|lower|up|down|flat|unchanged|green|red|"
                            r"in\s+the\s+(?:green|red)|in\s+on|(?:at|near)\s+(?:(?:the|its|session|new|record)\s+){1,2}"
                            r"(?:highs?|lows?))\b")
_PRICE_SUBJECTS = frozenset({"price", "prices", "it", "the price", "its price"})
# The bare exit verb is a held exit only when the position, a time or a price follows it.
_BARE_OBJECT = (r"(?=\s*(?:[.!?,;:)\"']|$)|\s+(?:our|my|it|them|half|all|some|everything|here|now|today|tonight|"
                r"tomorrow|soon|at|above|below|near|around|into|on|out)\b|\s+(?:the|this|that|these|those)\s+(?:long|"
                r"short|position|positions|trade|rest|remainder|remaining|whole|entire|full|lot|one|idea)\b|"
                r"\s+(?:of|out\s+of)\s+(?:\$|our\b|my\b|it\b|(?:the|this)\s+(?:long|short|position|trade|one)\b)|"
                r"\s+[$@\d])")
_UNCLEAR_BARE_EXIT_RE = _r(rf"(?:{_DOUBLE_NEGATOR}\s+not|\bwhy\s+not|(?:{_NT}|{_UNAPOSTROPHED})\s+(?:we|i))"
                           rf"(?:\s+(?:{_FILLER_ALT}))*\s+(?P<verb>close|exit|sell|cover|cut|get out|trim|reduce|"
                           rf"scale out|take (?:full |partial |some )?profits?)\b{_BARE_OBJECT}")
# NEVER DROPPED SILENTLY: an action word (a gerund, or a verb after "we" / "I") left in a clause whose negated
# exit was removed. A list on the HOLD side: a word it misses leaves the clause commentary, as before.
_ACTION_WORD_RE = _r(r"\b(?:adding|buying|selling|shorting|covering|closing|exiting|trimming|reducing|raising|"
                     r"lowering|moving|tightening|trailing|entering|scaling|cutting|doubling|increasing|reversing|"
                     r"flipping|re-?entering|going\s+(?:long|short)|getting\s+out|taking\s+(?:\w+\s+)?profits?|"
                     r"locking\s+in|booking|"
                     r"(?:we|i)(?:'ll|'re|'d|\s+will|\s+shall|\s+would|\s+are|\s+am|\s+now|\s+also|\s+then|\s+just|"
                     r"\s+instead)*\s+(?:add|buy|sell|short|cover|close|exit|trim|reduce|raise|lower|move|tighten|trail|"
                     r"enter|cut|double|increase|reverse|flip|re-?enter|go\s+(?:long|short)|get\s+out|"
                     r"take\s+(?:\w+\s+)?profits?|lock\s+in|book))\b")
_BARE_EXIT_CLASS = {"trim": MessageClass.REDUCE, "reduce": MessageClass.REDUCE, "scale out": MessageClass.REDUCE}
_JOINER_RE = _r(r"\b(?:or|nor|but|instead|rather|so|then|yet|while|whereas)\b|[;:]|\s[-\u2010-\u2015\u2212]\s")
_OR_START_RE = _r(r"^\s*(?:or|nor)\b(?!\s+(?:rather|instead|better)\b)")   # "or rather" corrects, not joins
_SUBJECTLESS_RE = _r(r"\s*(?:(?:also|then|now|just|instead|still|even|already)\s+)*")
_FILLERS_ONLY_RE = _r(rf"\s*(?:(?:{_FILLER_ALT})\s+)*")     # between "or" / "nor" and the verb it carries to
_CORRECTION_RE = _r(r"\s*(?:rather|instead|better)\b")       # "or rather": a correction, not a continuation
# The sentence rule (2): any negator word anywhere in a released action's own words.
_ANY_NEGATOR_RE = _r(rf"\b(?:not|no|never|neither|nor|none|nothing|nobody|nowhere|cannot|without|hardly|barely|"
                     rf"scarcely|nope)\b|{_NT}|{_UNAPOSTROPHED}\b|\b(?:rather than|instead of|far from)\b")
# The sentence rule (2): a hypothetical anywhere in a released action's own words ("Selling half here would be a
# mistake"). A list on the HOLD side, like _ANY_NEGATOR_RE.
_HYPOTHETICAL_RE = _r(rf"\b(?:would|could|might|may|ought)\b|\b(?:we|i|you|they){_APOS}d\b")
# The sentence rule (2): a finite verb or a modal AFTER a released action's verb phrase, in its clause: the gerund is
# then the subject of a statement, not an instruction ("selling half here is a mistake", "selling half can wait",
# "raising the stop to 87 is premature"). A list on the HOLD side, like _ANY_NEGATOR_RE.
_JUDGEMENT_AFTER_RE = _r(rf"\b(?:is|was|are|were|seems?|looks?|sounds?|feels?|makes?|can|will|should|must|needs?|"
                         rf"has|had|remains?|becomes?|means?)\b|{_APOS}s\b")
# The sentence rule (2): the only words that may stand before a released action's verb (commas and dashes
# aside). A closed list on purpose: whatever else stands there may be a negation no pattern reads.
_PLAIN_WORDS = frozenset({"and", "but", "so", "then", "now", "also", "just", "still", "already", "instead", "rather",
                          "or", "yet", "today", "here", "anyway", "simply", "therefore", "thus", "hence", "we", "i",
                          "are", "am", "will", "be", "our", "my", "we're", "we'll", "i'm", "i'll"})
_PLAIN_TOKEN_RE = re.compile(r"[^\s,\-\u2010-\u2015\u2212]+")
_TICKER_LEAD_RE = re.compile(r"\$[A-Za-z]{1,5}:?|:")
# The sentence rule: words skipped from the end of the phrase before a verb to find its subject.
_ACTOR_SKIP = frozenset({"not", "never", "no", "longer", "neither", "nor", "cannot", "yet", "also", "now", "just",
                         "still", "then", "instead", "even", "already", "really", "currently", "actually", "but",
                         "so", "and", "or", "anyway", "rather", "than", "is", "are", "was", "were", "am", "be",
                         "been", "being", "have", "has", "had", "do", "does", "did", "will", "would", "shall",
                         "should", "can", "could", "may", "might", "must", "to", "going", "planning", "looking",
                         "about", "ready", "willing", "on", "in", "any", "hurry", "rush", "a", "get", "got",
                         "getting", "go", "went", "'s", "'re", "'ve", "'ll", "'m"})
_PUBLISHER_WORDS = frozenset({"we", "i", "us", "our", "my", "we're", "we'll", "we've", "i'm", "i'll", "i've"})
_CONTRACTED_NEGATOR_RE = re.compile(rf"\w+{_NT}|(?:aren|isn|wasn|weren|don|doesn|didn|won|wouldn|can|couldn|shouldn|"
                                    r"haven|hasn|hadn)t")


def _head(text: str, start: int) -> tuple[str, int]:
    """NEGATED EXITS: the words the end-anchored patterns search before ``start``, and their offset in ``text``:
    at most the last _HEAD_CAP characters, from a word's start (so every search is bounded whatever the post's
    length: a negator, a five-word insertion and fillers fit many times over), and nothing before a line break
    (a "No" at one line's end never governs the next line's verb)."""
    lo = max(0, start - _HEAD_CAP)
    head = text[lo:start]
    if lo > 0 and not text[lo - 1].isspace():
        cut = re.search(r"\s", head)
        head, lo = (head[cut.end():], lo + cut.end()) if cut else ("", start)
    cut = max((b.end() for b in _LINE_BREAK_RE.finditer(head)), default=0)
    return head[cut:], lo + cut


def _negation_of(text: str, m: re.Match[str]) -> tuple[str | None, int]:
    """NEGATED EXITS: how a negation governs the verb matched at ``m`` ("clean", "unclear" or None) and where
    that negation starts in ``text`` (``m.start()`` when there is none)."""
    head, lo = _head(text, m.start())
    for rx in (_DOUBLE_NEGATION_RE, _WHY_NOT_RE, _NEGATIVE_QUESTION_RE, _QUESTION_INVERSION_RE):
        if (n := rx.search(head)) is not None:
            return "unclear", lo + n.start()
    n = _EXIT_NEGATION_RE.search(head) or _NOT_INSTEAD_RE.search(head)
    if n is None:
        return None, m.start()
    if _CLOSE_WORD_RE.search(m.group(0)) and _MARKET_CLOSE_AFTER_RE.match(text[m.end():m.end() + _HEAD_CAP]) \
            and not _market_actor(text, lo + n.start()):
        return "unclear", lo + n.start()   # "Not closing at the highs today": the market's close, or ours?
    return "clean", lo + n.start()         # ("$TLT is not closing above 90 today": the market's, no instruction)


def _market_actor(text: str, start: int) -> bool:
    """NEGATED EXITS: the subject before ``start`` is the market itself: a ticker, a known ETF, a series, bonds,
    stocks, the market, price or it."""
    head, _lo = _head(text, start)
    words, _tail = _subject(_phrase_before(head, len(head)))
    subject = " ".join(words)
    return bool(words) and (_MARKET_SUBJECT_RE.match(subject) is not None or subject.lower() in _PRICE_SUBJECTS)


def _unnegated_action_word(text: str, removed: list[tuple[int, int]]) -> bool:
    """NEGATED EXITS, never dropped silently: an action word (_ACTION_WORD_RE) stands in ``text`` outside the
    ``removed`` spans (the negated verbs with their negations) and outside an infinitive the clause reads,
    and no negation governs it ("we are not closing, we are adding": "adding"; "not adding or trimming": no)."""
    infinitives = [(i.start(), i.end()) for i in INFINITIVE_RE.finditer(text)]
    for w in _ACTION_WORD_RE.finditer(text):
        if any(a < w.end() and w.start() < b for a, b in [*removed, *infinitives]):
            continue
        head, _lo = _head(text, w.start())
        if not (_EXIT_NEGATION_RE.search(head) or _NOT_INSTEAD_RE.search(head) or _DOUBLE_NEGATION_RE.search(head)):
            return True
    return False


def _carry(status: str | None, gap: str) -> str | None:
    """NEGATED EXITS: the negation ``status`` of a verb, carried over ``gap`` (the words between it and the
    next verb, across the clause split too) to that next verb: when the last joining word of the gap is "or"
    or "nor" and only filler words follow it ("not trimming or adding": the same status); when other words
    follow it, it is unclear whether they correct or continue the negation ("or more precisely closing",
    "nor, frankly, closing": "unclear", held); a correction ("or rather closing") or any other joining word
    ("but", "then", ...) or none (a comma) ends it (None), and so does a gap longer than _HEAD_CAP characters
    (the search stays bounded). ("and" never stands between two verbs of one clause: the conjunction split
    cuts there.)"""
    if status is None or len(gap) > _HEAD_CAP:
        return None
    words = list(_JOINER_RE.finditer(gap))
    if not words or words[-1].group(0).strip().lower() not in ("or", "nor"):
        return None
    after = gap[words[-1].end():]
    if _FILLERS_ONLY_RE.fullmatch(after):
        return status
    return None if _CORRECTION_RE.match(after) else "unclear"


def _actor(text: str, start: int) -> str | None:
    """NEGATED EXITS, the sentence rule: whose action the verb that starts at ``start`` states, from the
    words before it back to the nearest phrase break: "publisher" (we, I, our, my), "other" (any other
    subject: "Dealers are not trimming", "$TLT is not closing", "nobody is raising") or None (none stated:
    the house headline style "Not closing, raising our stop")."""
    head, _lo = _head(text, start)
    phrase = _phrase_before(head, len(head))
    relative = list(_RELATIVE_RE.finditer(phrase))
    phrase = phrase[relative[-1].end():] if relative else phrase
    words = [_APOS_RE.sub("'", w.lower()) for w in re.findall(r"[\w$&'\u02bc\u2018]+", phrase)]
    while words and (words[-1] in _ACTOR_SKIP or _CONTRACTED_NEGATOR_RE.fullmatch(words[-1])
                     or _GERUND_RE.match(words[-1])):
        words.pop()
    if not words:
        return None
    return "publisher" if words[-1] in _PUBLISHER_WORDS else "other"


def _plain(lead: str) -> bool:
    """NEGATED EXITS, the sentence rule (2): only _PLAIN_WORDS, a "$TICKER:" prefix, commas and dashes stand
    in ``lead`` (the words before a released action's verb)."""
    return all(_APOS_RE.sub("'", t.lower()) in _PLAIN_WORDS or _TICKER_LEAD_RE.fullmatch(t)
               for t in _PLAIN_TOKEN_RE.findall(lead))


def _residual(text: str, removed: list[tuple[int, int]]) -> str:
    """``text`` with the ``removed`` spans (each negated verb with its negation) blanked, offsets kept."""
    chars = list(text)
    for a, b in removed:
        chars[a:b] = " " * (b - a)
    return "".join(chars)


POSSIBLY_NOT_OWN_ACTION = "POSSIBLY_NOT_OWN_ACTION"   # the one ambiguity code the candidate adds
# The underlying actions that create or increase exposure: the only readings that can get the code.
_HELD_ENTRY_ACTIONS = frozenset({Action.OPEN, Action.ADD})
SIDE_LONG_RE = _r(r"\b(?:longs?|buy|buying|bought)\b")
SIDE_SHORT_RE = _r(r"\b(?:shorts?|shorting|shorted|covering|covered|cover)\b")

SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z$\"'(])|\n+|;\s*")
CONJUNCTION = re.compile(r",?\s+and\s+|,\s+then\s+|,\s+")
PNL_RE = re.compile(r"(?<![\d.])([+-]?\d+(?:\.\d+)?)\s?%(?!\s+of\b)", re.IGNORECASE)
DATE_RE = _r(r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s*(?:\d{4})?|"
             r"\b(?:in|since|of|by|during|late|early|mid|this|last) (?:19|20)\d{2}\b")
# Trailing lookaheads: not a percentage, not inside a longer number, not a thousands group. The old
# `(?![\d,])` also rejected a comma after a decimal ("$31.20, stop"), which made the regex backtrack to "31".
PRICE_RE = re.compile(r"(?<![\w.$])\$?\s?(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)(?!\s*%)(?!\d)(?!,\d)")
STOP_WORD_RE = _r(r"\b(?:stop|stop[- ]loss|sl)\b")
TARGET_WORD_RE = _r(r"\b(?:target(?:ing)?|take[- ]profit|tp|objective)\b")
# A role word (entry, stop or target) may follow its number. A trailing "now" marks a quoted
# market price: a reference by default, never an entry (only explicit execution language sets ENTRY).
AFTER_ROLE_RE = _r(r"^\s*(?:(?P<stop>stop(?:[- ]loss)?|sl)|(?P<target>target|tp)|(?P<entry>entry|ent)|(?P<now>now))\b")
TRIGGER_WORD_RE = _r(r"\b(?:below|above|under|over|breaks?|breaking|break of|through|closes?|cross(?:es|ing)?)\b")
AT_WORD_RE = _r(r"(?:\b(?:at|here at|near|around|from|entry(?: at| of)?|entered at|price of|to)\b|@|:)\s*\$?\s*$")
WINDOW = 28
LEVEL_LINE_RE = _r(r"^\s*(?:stop(?:[- ]loss)?|target(?:ing)?|take[- ]profit|tp|sl|entry)\b[^a-z0-9$]{0,6}\$?\s?\d|"
                   r"^\s*~?\$?\d[\d,.]*\s+now\b")
_LEVEL_HOSTS = {MessageClass.OPEN, MessageClass.ADD, MessageClass.MODIFY, MessageClass.CONDITIONAL}


# ----------------------------------------------------------------------------- point-in-time context

@dataclass
class IdeaView:
    """The publisher's position as the interpreter understood it. Not the execution ledger."""
    idea_id: str
    source_id: str
    asset: str
    side: PositionSide
    opened_at: datetime
    closed_at: datetime | None = None
    stop_price: str | None = None
    target_price: str | None = None

    def is_open_as_of(self, moment: datetime) -> bool:
        return self.opened_at <= moment and (self.closed_at is None or self.closed_at > moment)


@dataclass
class PendingIntent:
    intent_id: str
    asset: str
    action: Action
    trigger: str | None
    created_at: datetime
    cancelled_at: datetime | None = None

    def is_pending_as_of(self, moment: datetime) -> bool:
        return self.created_at <= moment and (self.cancelled_at is None or self.cancelled_at > moment)


@dataclass
class KeptOpenMark:
    """NEGATED EXITS (see the comment block): an idea a negated or held exit kept open where main closed it.
    ``kept_at``: that exit's post. ``restated_at``: the post whose held same-side opening was read as the
    idea's restatement (the mark is then spent)."""
    kept_at: datetime
    restated_at: datetime | None = None


@dataclass
class PointInTimeContext:
    """Append-only view of the publisher's book. Every lookup is filtered by `as_of`, so a post is
    always interpreted against exactly the state that existed when it was published, whatever
    has been ingested since."""
    ideas: dict[str, IdeaView] = field(default_factory=dict)
    intents: dict[str, PendingIntent] = field(default_factory=dict)
    observed_posts: set[tuple[str, int]] = field(default_factory=set)   # eligible posts that advanced the book
    seen_posts: set[tuple[str, int]] = field(default_factory=set)       # every post shown to observe()
    kept_open: dict[str, KeptOpenMark] = field(default_factory=dict)    # NEGATED EXITS: idea id -> its mark

    def has_other_revision(self, source_id: str, revision: int) -> bool:
        return any(sid == source_id and rev != revision for sid, rev in self.seen_posts)

    def unspent_kept_open(self, asset: str, side: PositionSide, as_of: datetime) -> IdeaView | None:
        """NEGATED EXITS: the only open idea on ``asset`` and ``side`` as of ``as_of``, when it carries a mark set
        at or before ``as_of`` that no restatement has spent yet."""
        same = self.open_ideas(asset, as_of, side)
        if len(same) != 1:
            return None
        mark = self.kept_open.get(same[0].idea_id)
        if mark is None or mark.kept_at > as_of or mark.restated_at is not None:
            return None
        return same[0]

    def is_restated(self, idea_id: str, as_of: datetime) -> bool:
        """NEGATED EXITS: a held same-side opening was read as this idea's restatement at or before ``as_of``."""
        mark = self.kept_open.get(idea_id)
        return mark is not None and mark.restated_at is not None and mark.restated_at <= as_of

    def open_ideas(self, asset: str, as_of: datetime, side: PositionSide | None = None) -> list[IdeaView]:
        return sorted(
            (i for i in self.ideas.values()
             if i.asset == asset and i.is_open_as_of(as_of) and (side is None or i.side == side)),
            key=lambda i: (i.opened_at, i.idea_id),
        )

    def pending_intents(self, asset: str, as_of: datetime) -> list[PendingIntent]:
        return sorted((p for p in self.intents.values() if p.asset == asset and p.is_pending_as_of(as_of)),
                      key=lambda p: (p.created_at, p.intent_id))

    def stated_closed_ideas(self, asset: str, as_of: datetime, side: PositionSide | None = None) -> list[IdeaView]:
        """Ideas on ``asset`` (and ``side``) whose close the publisher had stated at or before ``as_of``."""
        return sorted(
            (i for i in self.ideas.values()
             if i.asset == asset and i.closed_at is not None and i.opened_at <= as_of and i.closed_at <= as_of
             and (side is None or i.side == side)),
            key=lambda i: (i.opened_at, i.idea_id),
        )


@dataclass(frozen=True)
class ConfirmedIdea:
    """One idea of the bot's execution ledger as the interpreter may see it: read-only, a snapshot
    taken once per ``interpret`` call. ``quantity`` moves only on broker fills."""
    side: PositionSide
    quantity: int
    status: str
    # The lot's family has one contract (a stock or ETF: no contract month, strike or right, and no
    # month selection in its recorded mapping terms). R3 and R4 act only on such lots; False when
    # unknown. R1 does not need it (it refers to the same idea, so to the same contract).
    single_contract: bool = False


# The bot's confirmed positions, keyed by the same idea id the publisher-book view uses
# ("<source_id>:<action_id>"). The runtime service passes a reader of its execution ledger.
ConfirmedPositions = Callable[[], "dict[str, ConfirmedIdea]"]


# ----------------------------------------------------------------------------- interpreter

@dataclass
class _Clause:
    text: str
    sentence: int
    joiner: str = ""         # the text the conjunction split removed before it (NEGATED EXITS only)
    asks: bool = False       # its sentence holds a "?" anywhere (NEGATED EXITS, the sentence rule only)


class TklInterpreter:
    def __init__(self, context: PointInTimeContext | None = None, backend: StructuredBackend | None = None,
                 *, external_processing_permitted: bool = False, lexicon: LexiconExtension | None = None,
                 confirmed_positions: ConfirmedPositions | None = None,
                 hold_possibly_not_own_entries: bool = False):
        self.context = context or PointInTimeContext()
        # [interpreter] follow_confirmed_positions (default off). None: today's interpreter, byte for
        # byte; nothing of the rule below runs. Otherwise a READ-ONLY reader of the bot's execution
        # ledger: the publisher's book (self.context) stays exactly as read, and a later CURRENT exit or
        # stop change on an asset where that book has no open idea refers to the one idea the publisher
        # stated closed while the bot still holds its shares (see _stated_closed_held); a past-tense
        # report of an exit there sends nothing and is surfaced (reported_held_lots). The interpreter
        # never writes the ledger; every action still goes through the gateway.
        self.confirmed_positions = confirmed_positions
        # The HOLD-on-ambiguity candidate for openings and additions only (see POSSIBLY_NOT_OWN_ACTION).
        # False: today's interpreter, byte for byte; nothing of the candidate runs.
        self.hold_possibly_not_own_entries = hold_possibly_not_own_entries
        self._actor_sentence: int | None = None
        self.backend = backend
        self.external_processing_permitted = external_processing_permitted
        self.lexicon = lexicon or LexiconExtension()
        self._verbs = _merge_verbs(VERBS, self.lexicon.verb_entries())
        self._strong_open = [STRONG_OPEN_RE] + [_r(x) for x in self.lexicon.open_present]
        self._summary_headers = [SUMMARY_RE] + [_r(x) for x in self.lexicon.summary_headers]

    # ------------------------------------------------------------------ public API

    def interpret(self, post: SourcePost) -> InterpretedPost:
        """Pure: reads the context as of `post.published_at`, never writes it."""
        if self.backend is not None:
            return self._interpret_with_backend(post)
        if self.confirmed_positions is None:
            classifications = self._classify(post)
            actions = [self._to_trade_action(c) for c in classifications]
        else:
            # One snapshot of the ledger per post: every clause of the post sees the same positions.
            held = dict(self.confirmed_positions())
            targets: dict[str, str] = {}
            classifications = self._classify(post, held=held, targets=targets)
            actions = [self._to_trade_action(c, targets.get(c.action_id)) for c in classifications]
        return InterpretedPost(source_id=post.source_id, post_id=post.post_id, revision=post.revision,
                               published_at=post.published_at, parsed=ParsedPost(actions=actions),
                               classifications=classifications,
                               price_readings=self._price_readings(post, classifications, actions))

    def _price_readings(self, post: SourcePost, classifications: list[Classification],
                        actions: list[TradeAction]) -> list[PriceReading]:
        """The additive structured price readings. Reads the classifications, never changes them, and
        can never raise (price_roles.safe_read_price_roles). When the clauses cannot be rebuilt (a fault,
        or a clause split that differs from ``_clauses``) the fault is counted and logged by its code
        and every reading carries NO_CLAUSE_CONTEXT: no reading is then tied to an action."""
        raw = post.text or ""
        try:
            try:
                units, fault = self._price_units_checked(_normalise(raw), classifications, actions)
                to_norm = _norm_offsets(raw)
            except Exception:  # noqa: BLE001
                units, fault, to_norm = [], "CLAUSE_CONTEXT_FAULT", None
            if fault is None:
                return safe_read_price_roles(raw, units, to_norm)
            note_fault(fault)
            return [r.model_copy(update={"reasons": [*r.reasons, "NO_CLAUSE_CONTEXT"]}) for r in safe_read_price_roles(raw)]
        except Exception:  # noqa: BLE001 - advisory output must never disturb the interpretation
            # even when counting the fault failed: count it again on the safe path and mark the readings
            safe_note_fault("CLAUSE_CONTEXT_FAULT")
            try:
                return [r.model_copy(update={"reasons": [*r.reasons, "NO_CLAUSE_CONTEXT"]})
                        for r in safe_read_price_roles(raw)]
            except Exception:  # noqa: BLE001
                return []

    def _price_units(self, text: str, classifications: list[Classification],
                     actions: list[TradeAction]) -> list[ClauseUnit]:
        """The clauses of ``_classify`` with their offsets and the classification each one produced
        (or, for a level line, its host), rebuilt in the same order without classifying again."""
        return self._price_units_checked(text, classifications, actions)[0]

    def _price_units_checked(self, text: str, classifications: list[Classification],
                             actions: list[TradeAction]) -> tuple[list[ClauseUnit], str | None]:
        """``_price_units`` and the public code of the reason it is empty, if that is a fault."""
        if not text.strip():
            return [], None
        spans = self._clause_spans(text)
        if [c.text for c, _ in spans] != [c.text for c in self._clauses(text)]:
            return [], "CLAUSE_SPLIT_MISMATCH"
        acts = {a.action_id: a for a in actions}

        def unit(c, start, end, kind):
            a = acts.get(c.action_id)
            return ClauseUnit(start=start, end=end, action_id=c.action_id, kind=kind, asset=c.asset,
                              named_assets=_named_assets(text[start:end]),
                              trading=a is not None and a.action != Action.NO_TRADE,
                              month_applicable=c.asset is None or c.asset in _SERIES_CODES,
                              past_execution=c.message_class in (MessageClass.RETROSPECTIVE, MessageClass.EXIT_ANNOUNCEMENT)
                              and c.underlying in (Action.OPEN, Action.ADD, Action.CLOSE, Action.REDUCE))
        summary_mode = self._is_summary(text)
        units: list[ClauseUnit] = []
        seen: list[Classification] = []
        ci = 0
        for clause, start in spans:
            end = start + len(clause.text)
            if summary_mode and _is_summary_clause(clause.text):
                units.append(ClauseUnit(start=start, end=end, action_id=None, trading=False, kind="OTHER"))
                continue
            host = next((c for c in reversed(seen) if c.message_class in _LEVEL_HOSTS), None) \
                if LEVEL_LINE_RE.match(clause.text) else None
            if host is not None:
                units.append(unit(host, start, end, "LEVEL_LINE"))
                continue
            c = classifications[ci] if ci < len(classifications) else None
            if c is not None and c.clause == clause.text[:200] and c.sentence == clause.sentence:
                ci += 1
                seen.append(c)
                units.append(unit(c, start, end, "CLAUSE"))
            else:   # a descriptive line of a summary post
                units.append(ClauseUnit(start=start, end=end, action_id=None, trading=False, kind="OTHER"))
        return units, None

    def _clause_spans(self, text: str) -> list[tuple[_Clause, int]]:
        """``_clauses`` with each clause's offset in ``text``."""
        out: list[tuple[_Clause, int]] = []
        parts, pos = [], 0
        for m in SENTENCE_SPLIT.finditer(text):
            parts.append((text[pos:m.start()], pos))
            pos = m.end()
        parts.append((text[pos:], pos))
        for s_index, (sentence, s_pos) in enumerate((p, q) for p, q in parts if p and p.strip()):
            stripped = sentence.strip()
            base = s_pos + (len(sentence) - len(sentence.lstrip()))
            cursor = 0
            for part in _split_conjunctions(stripped, self._verbs):
                if part.strip():
                    piece = part.strip()
                    at = stripped.find(piece, cursor)
                    at = cursor if at < 0 else at
                    cursor = at + len(piece)
                    out.append((_Clause(piece, s_index), base + at))
        return out

    def is_source_eligible(self, post: SourcePost) -> bool:
        """The canonical provenance rule, reused from the gateway: a post that `gate_source` would
        hold or block (edit, unverified author, repost, truncated text, timestamp faults) can neither
        advance the publisher-book context nor turn a past-tense exit into an order candidate."""
        is_edit = self.context.has_other_revision(post.source_id, post.revision)
        return gate_source(post.to_replay_source(), post.received_at, is_edit=is_edit) is None

    def observe(self, post: SourcePost, interpreted: InterpretedPost) -> None:
        """Advance the publisher-book view. Only source-eligible first revisions count; edits,
        reposts, truncated and unverified posts are interpreted but never change the context."""
        key = (post.source_id, post.revision)
        self.context.seen_posts.add(key)
        if key in self.context.observed_posts or not self.is_source_eligible(post):
            return
        self.context.observed_posts.add(key)
        when = post.published_at
        # NEGATED EXITS: the ideas this post's negated exits kept open (read before the book moves, as interpret did)
        kept = self._kept_open_ideas(post) if interpreted.backend == "deterministic" and self.backend is None \
            and any(i.is_open_as_of(when) for i in self.context.ideas.values()) else []
        for c in interpreted.classifications:
            if not c.asset or NEGATION_UNCLEAR in c.ambiguities:
                continue   # NEGATED EXITS: a reading held for its negation leaves the book as it was
            is_open = c.message_class == MessageClass.OPEN and c.tense == Tense.PRESENT
            is_stated = c.message_class == MessageClass.RETROSPECTIVE and c.underlying == Action.OPEN
            if (is_open or is_stated) and c.side is not None:
                if is_open and self.hold_possibly_not_own_entries and POSSIBLY_NOT_OWN_ACTION in c.ambiguities:
                    # Candidate V2: the interpreter itself judged this CURRENT opening possibly not the
                    # publisher's own (the gateway holds it), so it does not become an open idea; the
                    # publisher's genuine opening that follows is then not held as a duplicate. A stated
                    # position (is_stated) is reconciled, never held, so it still records the idea.
                    continue
                if is_stated and self.context.open_ideas(c.asset, when, c.side):
                    continue   # "we are long X from Y" restates a position already in view
                if is_open and "EXISTING_OPEN_IDEA_SAME_SIDE_IN_CONTEXT" in c.ambiguities:
                    restated = self.context.unspent_kept_open(c.asset, c.side, when)
                    if restated is not None:
                        # NEGATED EXITS: the held duplicate restates the idea a negated exit kept open (main
                        # had closed it, so this opening was main's one idea): no new idea; the mark is spent.
                        self.context.kept_open[restated.idea_id].restated_at = when
                        continue
                idea_id = f"{post.source_id}:{c.action_id}"
                self.context.ideas[idea_id] = IdeaView(
                    idea_id=idea_id, source_id=post.source_id, asset=c.asset, side=c.side, opened_at=when,
                    stop_price=_price(c, PriceRole.STOP), target_price=_price(c, PriceRole.TARGET))
            elif c.message_class in (MessageClass.CLOSE, MessageClass.RETROSPECTIVE, MessageClass.EXIT_ANNOUNCEMENT) \
                    and c.idea_reference:
                idea = self.context.ideas.get(c.idea_reference)
                if idea is not None and c.underlying == Action.CLOSE and idea.closed_at is None:
                    idea.closed_at = when
                    self.context.kept_open.pop(idea.idea_id, None)   # NEGATED EXITS: the close ends its mark
            elif c.message_class == MessageClass.MODIFY and c.idea_reference and c.tense == Tense.PRESENT:
                idea = self.context.ideas.get(c.idea_reference)
                if idea is not None:
                    idea.stop_price = _price(c, PriceRole.STOP) or idea.stop_price
                    idea.target_price = _price(c, PriceRole.TARGET) or idea.target_price
            elif c.message_class == MessageClass.CONDITIONAL:
                intent_id = f"{post.source_id}:{c.action_id}"
                self.context.intents[intent_id] = PendingIntent(
                    intent_id=intent_id, asset=c.asset, action=c.underlying,
                    trigger=_price(c, PriceRole.TRIGGER), created_at=when)
            elif c.message_class == MessageClass.CANCEL:
                for intent in self.context.pending_intents(c.asset, when):
                    intent.cancelled_at = when
        for idea_id in kept:   # NEGATED EXITS: set after the post's own readings; a spent mark is never renewed
            idea = self.context.ideas.get(idea_id)
            if idea is not None and idea.closed_at is None and idea_id not in self.context.kept_open:
                self.context.kept_open[idea_id] = KeptOpenMark(kept_at=when)

    def _kept_open_ideas(self, post: SourcePost) -> list[str]:
        """NEGATED EXITS: the ideas the post's negated exits kept open (_kept_open), from the clause marks of the
        same reading interpret made; the readings themselves are not used."""
        kept: list[str] = []
        self._classify(post, kept=kept)
        return kept

    @property
    def observed_posts(self) -> set[tuple[str, int]]:
        return self.context.observed_posts

    def ingest(self, post: SourcePost) -> InterpretedPost:
        interpreted = self.interpret(post)
        self.observe(post, interpreted)
        return interpreted

    # ------------------------------------------------------------------ AI backend (gated)

    def _interpret_with_backend(self, post: SourcePost) -> InterpretedPost:
        assert self.backend is not None
        if post.is_paid_content and not self.external_processing_permitted:
            raise PermissionError(
                "External AI processing of paid feed content is disabled until usage permission is "
                "confirmed (publisher terms; spec decision D-07). Pass external_processing_permitted=True "
                "only once the product owner has recorded that permission."
            )
        parsed = self.backend.parse(post.text)
        classifications = [
            Classification(action_id=a.action_id, message_class=_class_from_action(a), tense=_tense_from_timing(a.timing),
                           underlying=a.action, asset=a.source_market_symbol, side=a.position_side,
                           close_fraction=a.close_fraction, idea_reference=a.idea_reference,
                           clause="[ai backend]", ambiguities=list(a.ambiguities))
            for a in parsed.actions
        ]
        return InterpretedPost(source_id=post.source_id, post_id=post.post_id, revision=post.revision,
                               published_at=post.published_at, parsed=parsed, classifications=classifications,
                               backend="ai", price_readings=safe_read_price_roles(post.text))

    # ------------------------------------------------------------------ deterministic grammar

    def _classify(self, post: SourcePost, *, held: dict[str, ConfirmedIdea] | None = None,
                  targets: dict[str, str] | None = None, kept: list[str] | None = None) -> list[Classification]:
        """``held`` / ``targets``: only with follow_confirmed_positions (see ``_stated_closed_held``). ``kept``
        receives the ideas the post's negated exits kept open (NEGATED EXITS, observe only)."""
        text = _normalise(post.text)
        if not text.strip():
            return []
        eligible = self.is_source_eligible(post)
        summary_mode = self._is_summary(text)
        out: list[Classification] = []
        marks: list[dict] = []        # NEGATED EXITS: per classification in ``out`` (see _classify_clause)
        diverted: list[tuple[Classification, dict]] = []   # NEGATED EXITS: negated exits a summary post took in
        summary_parts: list[str] = []
        carried_asset: str | None = None
        previous: tuple[int, str | None, str] | None = None   # NEGATED EXITS: (sentence, negation, tail)
        self._actor_sentence = None   # candidate only: a sentence whose third-party subject was detected
        for clause in self._clauses(text):
            if summary_mode and _is_summary_clause(clause.text):
                summary_parts.append(clause.text)
                continue
            host = next((c for c in reversed(out) if c.message_class in _LEVEL_HOSTS), None) if LEVEL_LINE_RE.match(clause.text) else None
            if host is not None:
                # Level lines ("Stop: 86.", "Target: 95.", "Entry: 88.", "88.40 now.") belong to the most recent
                # instruction in the post, even when commentary sits between them.
                roles = {PriceRole.STOP, PriceRole.TARGET, PriceRole.ENTRY, PriceRole.REFERENCE}
                host_roles = {m.role for m in host.prices}
                host.prices.extend(m for m in _prices(clause.text, host.underlying, conditional=False)
                                   if m.role in roles and m.role not in host_roles)
                continue
            mark: dict = {}
            carried_in = (previous[1], previous[2] + clause.joiner) if previous is not None \
                and previous[0] == clause.sentence and previous[1] is not None else None
            c = self._classify_clause(clause, post, len(out) + 1, carried_asset, eligible,
                                      held=held, targets=targets, carried_in=carried_in, mark=mark)
            previous = (clause.sentence, mark.get("status"), mark.get("tail", ""))
            if c is None:
                continue
            if summary_mode and c.message_class == MessageClass.COMMENTARY:
                summary_parts.append(clause.text)   # descriptive lines of a summary post
                if mark.get("exit"):   # NEGATED EXITS: the sentence rule still sees it (its own list: no reading)
                    diverted.append((c, mark))
                continue
            if c.asset:
                carried_asset = c.asset
            out.append(c)
            marks.append(mark)
        _hold_sentence_partners(out, marks, diverted)
        if kept is not None:
            kept.extend(m["kept"] for m in [*marks, *(m for _c, m in diverted)] if m.get("kept"))
        if summary_parts:
            joined = " ".join(summary_parts)
            out.append(Classification(action_id=f"a{len(out) + 1}", message_class=MessageClass.POSITION_SUMMARY,
                                      tense=Tense.PRESENT, clause=joined[:200],
                                      prices=_prices(joined, None, conditional=False)))
        return out

    def _is_summary(self, text: str) -> bool:
        lines = [ln for ln in text.splitlines() if ln.strip()]
        if any(rx.search(text) for rx in self._summary_headers):
            return True
        return sum(1 for ln in lines if SUMMARY_LINE_RE.search(ln)) >= 2

    def _clauses(self, text: str) -> list[_Clause]:
        clauses: list[_Clause] = []
        for s_index, sentence in enumerate(p for p in SENTENCE_SPLIT.split(text) if p and p.strip()):
            stripped = sentence.strip()
            asks = "?" in stripped
            cursor = 0
            for part in _split_conjunctions(stripped, self._verbs):
                if part.strip():
                    piece = part.strip()
                    at = stripped.find(piece, cursor)
                    joiner = stripped[cursor:at] if at >= 0 else ""
                    cursor = (at if at >= 0 else cursor) + len(piece)
                    clauses.append(_Clause(piece, s_index, joiner, asks))
        return clauses

    def _classify_clause(self, clause: _Clause, post: SourcePost, index: int,
                         carried: str | None, eligible: bool, *, held: dict[str, ConfirmedIdea] | None = None,
                         targets: dict[str, str] | None = None, carried_in: tuple[str, str] | None = None,
                         mark: dict | None = None) -> Classification | None:
        """NEGATED EXITS. ``carried_in``: the clause before it in its sentence was negated: (that negation, the
        words after that clause's last verb and the split's joiner). ``mark`` receives, for the next clause and
        the sentence rule: ``status`` and ``negated`` (a negation governs this clause's verb), ``tail`` (the
        words after its last verb), ``exit`` (its exit was negated: read without it, or held), ``continues``
        (it continues the clause before), ``released`` (its reading is a verb the removal of its negated exit
        freed), ``exit_actor`` (the subject of its negated exit), and of its reading: ``negator`` (a negator
        word outside the removed negations), ``hypothetical`` (would, could, might, may), ``plain`` (_plain
        before its verb), ``judged`` (a finite verb or modal after its verb phrase), ``actor`` (its own subject) and
        ``asks`` (a "?" in its sentence)."""
        text = clause.text
        action_id = f"a{index}"
        ambiguities: list[str] = []
        asset, _ticker, asset_ambiguity = _asset(text)
        if asset is None and carried is not None:
            asset = carried   # "Closing our S&P short and going long at 6,700": the second clause inherits
        if asset_ambiguity:
            ambiguities.append(asset_ambiguity)

        verb = next(((cls, tense, m) for rx, cls, tense in self._verbs if (m := rx.search(text))), None)
        main_verb = verb   # NEGATED EXITS: the verb main reads (for the book, _kept_open)
        # NEGATED EXITS: only a clause whose verb is an exit is read differently.
        own_negation = None if verb is None else _negation_of(text, verb[2])[0]
        exit_negation = None
        removed: list[tuple[int, int]] = []   # each negated verb of the clause with its negation
        released = False                       # the reading is a verb that removing a negated exit freed
        if verb is not None and verb[0] in _EXIT_CLASSES:
            exit_negation, verb, removed, released = self._negated_exit(text, verb, carried_in=carried_in)
        if verb is not None and verb[0] == MessageClass.MODIFY and NEGATED_MODIFY_RE.search(text):
            verb, released = None, False   # "we are not moving our stop" changes nothing
        cancel = CANCEL_RE.search(text) is not None
        conditional = CONDITIONAL_RE.search(text) is not None
        infinitive = INFINITIVE_RE.search(text)
        if verb is None and infinitive is not None and not cancel:
            infinitive_negation, negated_at = _negation_of(text, infinitive)
            own_negation = own_negation or infinitive_negation
            if INFINITIVE_ACTION[infinitive.group("verb").lower()] in _EXIT_ACTIONS and infinitive_negation:
                exit_negation = infinitive_negation          # "we do not plan to exit"
                removed = [*removed, (negated_at, infinitive.end())]
                if infinitive_negation == "clean" and (conditional or _unnegated_action_word(text, removed)):
                    exit_negation = "unclear"                # never dropped silently: held, not commentary
                elif infinitive_negation == "clean":
                    infinitive = None
        if verb is None and infinitive is None and not cancel and exit_negation is None:
            bare = _UNCLEAR_BARE_EXIT_RE.search(text)    # "We can't not close", "Why not take profits here?"
            if bare is not None:
                verb = (_BARE_EXIT_CLASS.get(bare.group("verb").lower(), MessageClass.CLOSE), Tense.PRESENT, bare)
                exit_negation = "unclear"
        if mark is not None:
            reading = verb[2] if verb is not None else infinitive
            negation = exit_negation or own_negation
            mark["status"] = negation
            mark["negated"] = negation is not None
            mark["exit"] = exit_negation is not None and not cancel
            mark["continues"] = _OR_START_RE.match(text) is not None or (
                re.search(r"\band\b", clause.joiner, re.IGNORECASE) is not None and reading is not None
                and _SUBJECTLESS_RE.fullmatch(text[:reading.start()]) is not None)
            mark["released"] = released
            mark["asks"] = clause.asks
            mark["or_start"] = _OR_START_RE.match(text) is not None   # "or ..." / "nor ...", not "or rather"
            if negation is not None:   # a trailing "or" / "nor" of this clause may govern the next one's verb
                ends = [m.end() for rx, _cls, _tense in self._verbs for m in rx.finditer(text)]
                mark["tail"] = text[max([*ends, *(m.end() for m in INFINITIVE_RE.finditer(text))], default=len(text)):]
            if removed:
                mark["exit_actor"] = _actor(text, removed[0][0])
            if mark["exit"] and main_verb is not None and main_verb[0] in _EXIT_CLASSES and asset is not None \
                    and not conditional:
                mark["kept"] = _kept_open(self.context, text, main_verb[0], asset, post.published_at)
            if reading is not None:
                lead_from = max((b for _a, b in removed if b <= reading.start()), default=0)
                mark["negator"] = _ANY_NEGATOR_RE.search(_residual(text, removed)) is not None
                mark["hypothetical"] = _HYPOTHETICAL_RE.search(_residual(text, removed)) is not None
                mark["judged"] = _JUDGEMENT_AFTER_RE.search(_residual(text, removed), reading.end()) is not None
                mark["plain"] = _plain(text[lead_from:reading.start()])
                mark["actor"] = _actor(text, reading.start())
        commentary_words = COMMENTARY_RE.search(text) is not None

        if cancel:
            message_class, tense, underlying = MessageClass.CANCEL, Tense.PRESENT, Action.NO_TRADE
        elif conditional and (verb is not None or infinitive is not None):
            message_class, tense = MessageClass.CONDITIONAL, Tense.FUTURE
            if infinitive is not None:
                underlying = INFINITIVE_ACTION[infinitive.group("verb").lower()]
            else:
                underlying = _ACTION_FOR_CLASS.get(verb[0], Action.NO_TRADE)
        elif verb is None or (verb[0] == MessageClass.OPEN and commentary_words):
            if verb is None and infinitive is not None and not commentary_words:
                message_class, tense = MessageClass.CONDITIONAL, Tense.FUTURE
                underlying = INFINITIVE_ACTION[infinitive.group("verb").lower()]
                ambiguities.append("FUTURE_INTENT_WITHOUT_EXPLICIT_CONDITION")
            else:
                message_class, tense, underlying = MessageClass.COMMENTARY, Tense.PRESENT, Action.NO_TRADE
        else:
            base, tense, _ = verb
            underlying = _ACTION_FOR_CLASS[base]
            message_class = MessageClass.RETROSPECTIVE if tense == Tense.PAST else base

        fraction = _fraction(text)
        if underlying == Action.REDUCE and fraction is None and not PARTIAL_RE.search(text) \
                and message_class != MessageClass.CONDITIONAL:
            underlying = Action.CLOSE          # "took profits on X" with no partial marker reads as a full exit
            if message_class == MessageClass.REDUCE:
                message_class = MessageClass.CLOSE
        if underlying == Action.CLOSE and fraction is not None:
            underlying = Action.REDUCE
            if message_class == MessageClass.CLOSE:
                message_class = MessageClass.REDUCE

        side = _side(text, underlying)
        prices = _prices(text, underlying, conditional=(message_class == MessageClass.CONDITIONAL))
        actionable = message_class in (MessageClass.OPEN, MessageClass.ADD, MessageClass.REDUCE, MessageClass.CLOSE,
                                       MessageClass.MODIFY, MessageClass.CONDITIONAL, MessageClass.RETROSPECTIVE)
        if actionable and asset is None:
            ambiguities.append("ASSET_UNRESOLVED")

        idea_reference = None
        follow: str | None = None     # follow_confirmed_positions only: the bot-held idea (see _stated_closed_held)
        r4_lots: list[IdeaView] = []  # follow_confirmed_positions only: R4's bot-held stated-closed lots
        matches: list[IdeaView] = []
        if asset is not None and underlying in (Action.ADD, Action.REDUCE, Action.CLOSE, Action.MODIFY) \
                and message_class != MessageClass.CONDITIONAL:
            matches = self.context.open_ideas(asset, post.published_at, side)
            if len(matches) == 1 and underlying == Action.ADD and self.context.is_restated(matches[0].idea_id,
                                                                                           post.published_at):
                # NEGATED EXITS: an addition to an idea whose held duplicate opening was read as its restatement
                # (observe) is read as with the second idea that opening would have recorded: held.
                ambiguities.append("MULTIPLE_OPEN_IDEAS_IN_CONTEXT")
            elif len(matches) == 1:
                idea_reference = matches[0].idea_id
                side = side or matches[0].side
                if underlying in _FOLLOW_ACTIONS and _nothing_held(held, idea_reference):
                    # R4: the publisher's open idea is one the bot never took (an opening R3 held);
                    # the bot's shares are the stated-closed lot on the same side. Never across
                    # contracts: only a lot in a single-contract family (no month or strike) is used.
                    lots = r4_lots = _single_contract(self._stated_closed_held(asset, post.published_at,
                                                                               matches[0].side, held), held)
                    if len(lots) == 1:
                        follow = lots[0].idea_id
                    elif lots and message_class != MessageClass.RETROSPECTIVE:
                        ambiguities.append(MULTIPLE_CONFIRMED_POSITIONS_OF_STATED_CLOSED_IDEAS)
            elif not matches:
                recovered = self._stated_closed_held(asset, post.published_at, side, held) \
                    if underlying in _FOLLOW_ACTIONS else []
                if len(recovered) == 1:
                    follow = recovered[0].idea_id
                    side = side or recovered[0].side
                elif recovered:
                    if message_class != MessageClass.RETROSPECTIVE:
                        ambiguities.append(MULTIPLE_CONFIRMED_POSITIONS_OF_STATED_CLOSED_IDEAS)
                elif message_class != MessageClass.RETROSPECTIVE:
                    ambiguities.append("NO_OPEN_IDEA_IN_CONTEXT")
            else:
                ambiguities.append("MULTIPLE_OPEN_IDEAS_IN_CONTEXT")

        exit_kind = None
        if message_class == MessageClass.RETROSPECTIVE and underlying in (Action.CLOSE, Action.REDUCE):
            if STOP_TRIGGERED_RE.search(text):
                exit_kind = "stop_triggered"          # broker-side stop may already have fired: reconcile
            elif RECAP_RE.search(text):
                exit_kind = "recap"
            elif eligible and matches and not r4_lots:
                # Fresh announcement of a completed publisher exit against a position the follower
                # still holds: a reduce-only candidate for the canonical gateway. Several candidate
                # positions keep the ambiguity, which the gateway turns into HOLD.
                # follow_confirmed_positions: a past-tense exit is a REPORT, never an order for a
                # bot-held lot of a stated-closed idea. In R1's situation (no open idea: ``matches``
                # is empty) and in R4's (the publisher's one open idea is one the bot never took and
                # ``r4_lots`` holds its stated-closed lots on that side) it stays RETROSPECTIVE and
                # only reconciles; the service surfaces the lot (reported_held_lots). With the switch
                # off ``r4_lots`` is always empty: exactly main.
                message_class, exit_kind = MessageClass.EXIT_ANNOUNCEMENT, "announcement"
                ambiguities = [a for a in ambiguities if a != "NO_OPEN_IDEA_IN_CONTEXT"]
        if self.hold_possibly_not_own_entries and message_class not in (MessageClass.COMMENTARY, MessageClass.CANCEL):
            cue = self._not_own_cue(clause, verb, infinitive)
            if cue is not None and underlying in _HELD_ENTRY_ACTIONS:
                ambiguities.append(POSSIBLY_NOT_OWN_ACTION)   # the reading stands; the gateway holds it
        if asset is not None and message_class == MessageClass.OPEN and side is not None \
                and self.context.open_ideas(asset, post.published_at, side):
            ambiguities.append("EXISTING_OPEN_IDEA_SAME_SIDE_IN_CONTEXT")
        r3_lots = _single_contract(self._stated_closed_held(asset, post.published_at, side, held), held) \
            if asset is not None and message_class == MessageClass.OPEN and side is not None else []
        if r3_lots:
            # R3: the bot still holds shares of an idea the publisher stated closed on this asset and
            # side; a new opening is not placed on top of them (the gateway holds it). Only a lot in a
            # single-contract family counts: in a month- or strike-selected family the new idea may be
            # another contract, so a reopening there is decided as on main.
            ambiguities.append(CONFIRMED_POSITION_OF_STATED_CLOSED_IDEA)
            if len(r3_lots) > 1:
                ambiguities.append(MULTIPLE_CONFIRMED_POSITIONS_OF_STATED_CLOSED_IDEAS)
        if follow is not None and targets is not None and message_class in _FOLLOW_CLASSES:
            targets[action_id] = follow   # the trade action carries the bot-held idea; the reading keeps None
        if message_class == MessageClass.OPEN and side is None:
            ambiguities.append("SIDE_UNCLEAR")
        if message_class == MessageClass.OPEN and not any(rx.search(text) for rx in self._strong_open):
            ambiguities.append("HEADLINE_POSITION_LINE_WITHOUT_ENTRY_VERB")   # "Long $TLT at 88" alone: entry or summary?
        if message_class == MessageClass.OPEN and verb is not None and re.search(r"\bwe are (?:long|short)\b", text, re.IGNORECASE) \
                and not re.search(r"\bnow\b", text, re.IGNORECASE):
            ambiguities.append("POSITION_STATEMENT_OR_ENTRY")
        if exit_negation == "unclear" and message_class not in (MessageClass.COMMENTARY, MessageClass.CANCEL):
            ambiguities.append(NEGATION_UNCLEAR)   # NEGATED EXITS: held, and the book is left as it was

        return Classification(action_id=action_id, message_class=message_class, tense=tense, underlying=underlying,
                              asset=asset, side=side, prices=prices, close_fraction=fraction,
                              idea_reference=idea_reference, exit_kind=exit_kind, clause=text[:200],
                              sentence=clause.sentence, ambiguities=[a for a in dict.fromkeys(ambiguities) if a])

    def _negated_exit(self, text: str, base, *, carried_in: tuple[str, str] | None):
        """NEGATED EXITS. ``base`` is the exit verb main reads. Returns (status, the verb to read, the removed
        spans: each negated verb with its negation, released). Status None: no negation governs it, the
        reading stands. "unclear": it is kept and the reading is held. "clean": the clause is read as if every
        negated verb were not there: the verb main would choose among the others, by lexicon order and then
        position (released: the sentence rule decides whether it may act), or none (no instruction), unless
        the clause still holds a condition or an unnegated action word: then the exit is held ("unclear")."""
        hits = [(i, m) for i, (rx, _cls, _tense) in enumerate(self._verbs) for m in rx.finditer(text)]
        occurrences: list[list[tuple[int, re.Match[str]]]] = []   # verb occurrences in text order
        for h in sorted(hits, key=lambda h: (h[1].start(), -h[1].end())):
            if occurrences and h[1].start() < max(m.end() for _i, m in occurrences[-1]):
                occurrences[-1].append(h)
            else:
                occurrences.append([h])
        status: list[str | None] = []
        removed: list[tuple[int, int]] = []
        for k, occurrence in enumerate(occurrences):
            first, last = min(m.start() for _i, m in occurrence), max(m.end() for _i, m in occurrence)
            found = [_negation_of(text, m) for _i, m in occurrence]
            s = "unclear" if any(f == "unclear" for f, _at in found) else \
                "clean" if any(f == "clean" for f, _at in found) else None
            at = min((a for f, a in found if f == s), default=first)
            if s is None and k == 0 and carried_in is not None:
                # "We are not adding, or trimming the long"; "We are not trimming nor, frankly, closing"
                s, at = _carry(carried_in[0], carried_in[1] + text[:first]), 0
            elif s is None and k > 0 and status[k - 1] is not None:
                end = max(m.end() for _i, m in occurrences[k - 1])
                s, at = _carry(status[k - 1], text[end:first]), end   # "not trimming or adding": both verbs
            status.append(s)
            if s is not None:
                removed.append((at, last))
        b = next(k for k, occurrence in enumerate(occurrences)
                 if any(m.start() < base[2].end() and base[2].start() < m.end() for _i, m in occurrence))
        if status[b] is None:
            return None, base, [], False   # main's reading stands; its words are checked whole as a partner
        if status[b] == "unclear":
            return "unclear", base, removed, False
        free = [h for k, occurrence in enumerate(occurrences) if status[k] is None for h in occurrence]
        if not free:
            if CONDITIONAL_RE.search(text) or _unnegated_action_word(text, removed):
                return "unclear", base, removed, False   # never dropped silently: held, not commentary
            return "clean", None, removed, False
        i, m = min(free, key=lambda h: (h[0], h[1].start()))
        _rx, cls, tense = self._verbs[i]
        return "clean", (cls, tense, m), removed, True

    def _stated_closed_held(self, asset: str, as_of: datetime, side: PositionSide | None,
                            held: dict[str, ConfirmedIdea] | None) -> list[IdeaView]:
        """follow_confirmed_positions. The ideas on ``asset`` (and ``side``) whose close the publisher
        stated at or before ``as_of`` while the bot's ledger still holds shares of them on the same side
        (quantity > 0). Empty when the switch is off.

        R1: a CURRENT EXIT or STOP CHANGE (CLOSE, REDUCE, MODIFY) on an asset where the publisher's
        book has no open idea refers to the one such idea; several hold
        (MULTIPLE_CONFIRMED_POSITIONS_OF_STATED_CLOSED_IDEAS). Never an ADD (R2: no rule of this
        switch creates or increases exposure). A PAST-TENSE exit (a fresh announcement, a recap, a
        stop-triggered report) never refers to it: it stays RETROSPECTIVE, sends nothing, and the
        service raises EXIT_REPORTED_POSITION_STILL_HELD (R5, ``reported_held_lots``).
        R3: a new OPENING on an asset and side with such an idea is held
        (CONFIRMED_POSITION_OF_STATED_CLOSED_IDEA): no second lot on top of the old one.
        R4: when the publisher's book has one open idea the bot holds nothing of (no ledger record, or
        closed / never filled, nothing working: typically the opening R3 held) and there is exactly one
        such idea on its side, an exit or stop change ACTS on that bot-held idea (the trade action)
        while the reading keeps the publisher's idea (``observe`` closes or amends it in the book).
        A past-tense exit there is a report as under R1 (RETROSPECTIVE, no order, R5).
        R3 and R4 never act across contracts: they count only lots whose family has a single contract
        (``ConfirmedIdea.single_contract``); in a month- or strike-selected family only R1 and R2 apply."""
        if held is None:
            return []
        out = []
        for idea in self.context.stated_closed_ideas(asset, as_of, side):
            pos = held.get(idea.idea_id)
            if pos is not None and pos.quantity > 0 and pos.side == idea.side:
                out.append(idea)
        return out

    def reported_held_lots(self, post: SourcePost, interpreted: InterpretedPost,
                           held: dict[str, ConfirmedIdea]) -> list[tuple[str, str]]:
        """follow_confirmed_positions (R5). Called by the service AFTER the post was decided and
        ``observe``d, with a fresh ledger snapshot ``held``: the (action_id, bot-held idea id) pairs
        for which the post REPORTS an exit (a clause read RETROSPECTIVE with underlying CLOSE or
        REDUCE: a fresh past-tense announcement R1 or R4 kept as a report, a stop-triggered report, a
        recap) on an asset (and side) where the ledger still holds shares of an idea the publisher
        has stated closed, including an idea this very post closed in the publisher's book (a report
        that only reconciles). Read-only: it writes neither the context nor the ledger and sends
        nothing. Empty when the switch is off, for the AI backend and for a post that is not
        source-eligible. A fresh announcement of an open idea (EXIT_ANNOUNCEMENT) is not a report:
        it is main's current reduce-only close and the gateway decides it."""
        if self.confirmed_positions is None or interpreted.backend != "deterministic" \
                or not self.is_source_eligible(post):
            return []
        out: list[tuple[str, str]] = []
        for c in interpreted.classifications:
            if c.message_class != MessageClass.RETROSPECTIVE or c.underlying not in (Action.CLOSE, Action.REDUCE) \
                    or not c.asset or NEGATION_UNCLEAR in c.ambiguities:   # a held negation reports nothing
                continue
            for idea in self._stated_closed_held(c.asset, post.published_at, c.side, held):
                if all(idea.idea_id != seen for _, seen in out):
                    out.append((c.action_id, idea.idea_id))
        return out

    def lot_reach(self, idea_id: str, held: dict[str, ConfirmedIdea], as_of: datetime) -> tuple[str, object]:
        """For the operator's alert text (EXIT_REPORTED_POSITION_STILL_HELD): what a later CURRENT
        close, reduction or stop change of the publisher on the asset and side of the bot-held,
        stated-closed idea ``idea_id`` would refer to as of ``as_of``, by the rules above. Read-only.
        ("OFF", None): the switch is off (no rule reaches the lot); ("REACHES", None): R1 or R4 takes
        it to this lot; ("MULTIPLE", n): n such lots, every exit and stop change there is held;
        ("OTHER_IDEA", idea id): the publisher's book has its own open idea there, which it refers to."""
        idea = self.context.ideas.get(idea_id)
        if self.confirmed_positions is None or idea is None:
            return "OFF", None
        lots = self._stated_closed_held(idea.asset, as_of, idea.side, held)
        opened = self.context.open_ideas(idea.asset, as_of, idea.side)
        if not opened:
            return ("REACHES", None) if len(lots) == 1 else ("MULTIPLE", len(lots))
        if len(opened) == 1 and _nothing_held(held, opened[0].idea_id):
            single = _single_contract(lots, held)
            if len(single) > 1:
                return "MULTIPLE", len(single)
            if [i.idea_id for i in single] == [idea_id]:
                return "REACHES", None
        return "OTHER_IDEA", opened[0].idea_id if len(opened) == 1 else len(opened)

    def _not_own_cue(self, clause: _Clause, verb, infinitive) -> str | None:
        """Candidate only. The construction (see POSSIBLY_NOT_OWN_ACTION) that suggests the verb the
        base reading used is not the publisher's own action, or None. Remembers a detected third-party
        subject so that the subject-less rest of the same sentence is detected too."""
        text = clause.text
        carried = self._actor_sentence == clause.sentence
        cue = None
        if verb is not None and verb[0] in _AUTHOR_CHECKED:
            cue = _not_own_action(text, verb[2], carried_actor=carried)
        elif verb is None and infinitive is not None and _is_negated(text, infinitive.start()):
            cue = "negated_infinitive"   # "we do not plan to exit"
        if cue in ("actor", "carried_actor"):
            self._actor_sentence = clause.sentence
        return cue

    def _to_trade_action(self, c: Classification, follow: str | None = None) -> TradeAction:
        """``follow`` (follow_confirmed_positions only): the bot-held idea the action acts on when it is
        not the publisher's idea of the reading (``c.idea_reference`` stays the publisher's book)."""
        ticker = c.asset if c.asset and c.asset not in _SERIES_CODES else None
        instrument = None
        basis = PriceBasis.UNKNOWN
        if ticker:
            instrument = Instrument(asset_class=AssetClass.ETF if ticker in KNOWN_ETFS else AssetClass.EQUITY, symbol=ticker)
            basis = PriceBasis.TRADED_CONTRACT
        elif c.asset:
            basis = PriceBasis.SOURCE_SERIES
        timing = {
            MessageClass.CONDITIONAL: Timing.CONDITIONAL, MessageClass.RETROSPECTIVE: Timing.HISTORICAL,
            MessageClass.COMMENTARY: Timing.COMMENTARY, MessageClass.POSITION_SUMMARY: Timing.COMMENTARY,
        }.get(c.message_class, Timing.CURRENT)   # EXIT_ANNOUNCEMENT is CURRENT: the gateway decides
        action = c.underlying if c.message_class not in (MessageClass.COMMENTARY, MessageClass.POSITION_SUMMARY,
                                                         MessageClass.CANCEL) else Action.NO_TRADE
        explicit = c.message_class in (MessageClass.OPEN, MessageClass.ADD, MessageClass.REDUCE, MessageClass.CLOSE,
                                       MessageClass.MODIFY, MessageClass.CONDITIONAL, MessageClass.RETROSPECTIVE,
                                       MessageClass.EXIT_ANNOUNCEMENT) and c.asset is not None
        entry = _price(c, PriceRole.ENTRY) if action in (Action.OPEN, Action.ADD) else None
        reason = f"{c.message_class.value}/{c.tense.value}" + (f"/{c.exit_kind}" if c.exit_kind else "")
        reference = c.idea_reference
        if follow is not None and action in _FOLLOW_ACTIONS:
            reference, reason = follow, reason + "/confirmed_position"
        return TradeAction(
            action_id=c.action_id, action=action, timing=timing, instrument=instrument, position_side=c.side,
            idea_reference=reference if action != Action.OPEN else None,
            atomic_group=None, price_basis=basis, source_market_symbol=c.asset,
            entry_reference=entry, stop_price=_price(c, PriceRole.STOP) if action in (Action.OPEN, Action.MODIFY) else None,
            target_price=_price(c, PriceRole.TARGET) if action in (Action.OPEN, Action.MODIFY) else None,
            close_fraction=c.close_fraction if action == Action.REDUCE else None,
            explicit_instruction=explicit, evidence=[c.clause] if explicit else [],
            ambiguities=list(c.ambiguities), reason=reason,
        )


def _hold_sentence_partners(out: list[Classification], marks: list[dict],
                            diverted: list[tuple[Classification, dict]] = ()) -> None:
    """NEGATED EXITS, the sentence rule: NOTHING IS RELEASED BY REMOVING A NEGATED EXIT. Where a clause's exit
    was negated (read without it, or held), with NEGATION_UNCLEAR:
    (1) every OPEN or ADD of the sentence is held, whatever its subject, wording or market: main read the
        clause as the exit, and a partner opening or addition failed with that false exit in its atomic group
        ("Not trimming but adding" and "We are not closing, and we are adding at 89" are held, as on main);
    (2) a MODIFY, REDUCE, CLOSE or exit announcement that the removal released (``released``: the clause's own
        other verb; or any of them of the same sentence and market, which today's atomic group tied to the
        false exit) is held unless it is plainly the publisher's own (see the NEGATED EXITS comment): no
        negator word in its words, no subject but the publisher (its own, else the negated exit's), plain
        words before its verb, no "?" in its sentence, it does not continue the negated clause, and an exit
        names no price of its own.
    LATER SENTENCES OF THE POST: the gateway processes a post's actions in order on the ledger they leave, so
    main's false close of a market made every later action of the post on that market's idea fail ("We are not
    closing. Real money is adding to longs at 88.50": main sold and the addition failed). An action of a later
    sentence on the market of a negated exit is therefore treated as a partner too: (1) and (2) apply.
    POSITION-SUMMARY POSTS: a negated exit a summary post took into its summary (``diverted``: its reading and
    mark, no reading in ``out``) counts as a negated exit all the same ("Current positions: ... We are not closing
    our long, adding to our long at 88.50" holds the addition, where main held the sentence).
    Every other clause (an earlier sentence, another market in another sentence) is untouched. ``out`` and
    ``marks`` are appended together in ``_classify``, one mark per classification, so the pairs always match; the
    diverted marks are a list of their own."""
    exits = [(c, mark) for c, mark in zip(out, marks, strict=True) if mark.get("exit")] + list(diverted)
    if not exits:
        return
    sentences = {c.sentence for c, _mark in exits}
    markets = {(c.sentence, c.asset) for c, _mark in exits}
    first_on: dict[str, int] = {}   # each market with a negated exit: its first such sentence
    actors: dict[int | str, str] = {}   # the negated exit's subject, by sentence and by market
    for c, mark in exits:
        if c.asset is not None:
            first_on[c.asset] = min(first_on.get(c.asset, c.sentence), c.sentence)
        for key in (c.sentence, c.asset):
            if mark.get("exit_actor") and key is not None and key not in actors:
                actors[key] = mark["exit_actor"]
    # A serial list under one negator ("We are not trimming, selling half, or closing the long here": none of
    # these): in a sentence with a negated exit, a later clause that begins "or" / "nor" reaches back to it, and
    # every clause from the negated exit to that one is held. ("or rather" is a correction: not an "or" start.)
    first_exit: dict[int, int] = {}
    for k, mark in enumerate(marks):
        if mark.get("exit") and out[k].sentence not in first_exit:
            first_exit[out[k].sentence] = k
    or_reach: dict[int, int] = {}   # sentence -> the last "or" / "nor" clause after its negated exit
    for k, mark in enumerate(marks):
        s = out[k].sentence
        if mark.get("or_start") and s in first_exit and k > first_exit[s]:
            or_reach[s] = k
    held: set[int] = set()
    for k, (c, mark) in enumerate(zip(out, marks, strict=True)):
        later = c.asset in first_on and c.sentence > first_on[c.asset]   # a later sentence, same market
        if c.sentence not in sentences and not later:
            continue
        if c.message_class in _ENTRY_CLASSES:
            hold = True                                                           # (1)
        elif c.message_class in _RELEASABLE_CLASSES and (mark.get("released") or (
                not mark.get("exit") and ((c.sentence, c.asset) in markets or later))):   # (2)
            before = k > 0 and out[k - 1].sentence == c.sentence and bool(
                marks[k - 1].get("exit") or marks[k - 1].get("negated") or k - 1 in held)
            actor = mark.get("actor") or mark.get("exit_actor") or actors.get(c.sentence) or actors.get(c.asset)
            own_negation = mark.get("negated") and not mark.get("released")   # a released verb's is the exit's
            # an exit at a price of its own: the order would go at the quote, not at the publisher's level
            priced_exit = c.message_class in _EXIT_CLASSES and bool(c.prices)
            in_list = c.sentence in or_reach and first_exit[c.sentence] < k <= or_reach[c.sentence]
            hold = bool(own_negation or mark.get("negator") or actor == "other" or not mark.get("plain")
                        or mark.get("asks") or (mark.get("continues") and before) or priced_exit
                        or mark.get("hypothetical") or mark.get("judged") or in_list)
        else:
            hold = False
        if hold:
            held.add(k)
            if NEGATION_UNCLEAR not in c.ambiguities:
                c.ambiguities.append(NEGATION_UNCLEAR)


def _is_summary_clause(text: str) -> bool:
    """Header or listed-position line of a summary post. An explicit instruction ("We are now short
    $SPY at 685", "Closing our $TLT long") never matches, so it survives inside a summary post."""
    return SUMMARY_RE.search(text) is not None or SUMMARY_LINE_RE.match(text) is not None


# ----------------------------------------------------------------------------- replay runner

@dataclass
class ReplayStep:
    post: SourcePost
    interpreted: InterpretedPost
    result: ReplayResult


QuoteProvider = Callable[[SourcePost, datetime], dict[str, Quote]]


def replay_posts(posts: list[SourcePost], coordinator: PaperEventReplay, interpreter: TklInterpreter,
                 quotes_for: QuoteProvider, *, lag_seconds: float = 0.0) -> list[ReplayStep]:
    """Point-in-time replay in availability order (receipt for live posts, edit time for later
    revisions, publication otherwise): interpret, authorize and fill through the Sprint 1.1
    coordinator, then advance the context. `now` is the real receipt time for live posts and
    `available_at + lag_seconds` for archive or synthetic posts (archive receipt times are not
    latencies, see docs/research/G0_EVENT_SCHEMA.md)."""
    steps: list[ReplayStep] = []
    for post in sorted(posts, key=lambda p: (p.available_at, p.revision, p.post_id)):
        interpreted = interpreter.interpret(post)
        now = post.received_at if post.is_live else post.available_at + timedelta(seconds=lag_seconds)
        parsed = group_linked_actions(interpreted)
        result = coordinator.process(post.to_replay_source(), parsed, quotes_for(post, now), now=now)
        interpreter.observe(post, interpreted)
        steps.append(ReplayStep(post=post, interpreted=interpreted, result=result))
    return steps


def group_linked_actions(interpreted: InterpretedPost) -> ParsedPost:
    """Fill-capable actions (CURRENT timing) from the same sentence on the same asset form one
    atomic group (ADD + MODIFY, CLOSE + OPEN reversal). Different assets stay independent, and
    historical, conditional or commentary clauses never join a group: they cannot fill, so
    grouping them would only turn their RECONCILE / HOLD into an atomic rejection of the rest."""
    by_key: dict[tuple[int, str], list[str]] = {}
    actions = []
    by_id = {}
    for a in interpreted.parsed.actions:
        c = next(x for x in interpreted.classifications if x.action_id == a.action_id)
        by_id[a.action_id] = (a, c)
        if a.action != Action.NO_TRADE and a.timing == Timing.CURRENT and c.asset:
            by_key.setdefault((c.sentence, c.asset), []).append(a.action_id)
    for key, ids in by_key.items():
        by_key[key] = _without_held_entries(ids, by_id)
    groups = {aid: f"s{k[0]}-{k[1]}" for k, ids in by_key.items() if len(ids) > 1 for aid in ids}
    for a in interpreted.parsed.actions:
        actions.append(a.model_copy(update={"atomic_group": groups.get(a.action_id)}) if a.action_id in groups else a)
    return ParsedPost(actions=actions, summary=interpreted.parsed.summary)


def _without_held_entries(ids: list[str], by_id: dict) -> list[str]:
    """Candidate only (hold_possibly_not_own_entries; with the switch off no reading carries
    POSSIBLY_NOT_OWN_ACTION, so this returns ``ids`` unchanged). THE GROUP RULE, unconditional: an action
    that carries POSSIBLY_NOT_OWN_ACTION (only an opening or addition can) never joins an atomic group;
    the gateway holds it on its own, and the other members of its sentence and asset are grouped among
    themselves exactly as before (two or more: a group; one: a single action). So the candidate never
    holds an exit, a reduction or a stop change, directly or through a group.
    Known price: a doubtful exit beside a held entry is decided as if the entry clause were not there,
    so it can execute where today's grouping happened to hold it (a third party's close beside a third
    party's addition sells the long). Such an order only reduces exposure. A NEGATED exit is no
    instruction (NEGATED EXITS), so "We are not adding to the long at N, and we are not exiting this
    position here." sells nothing."""
    return [i for i in ids if POSSIBLY_NOT_OWN_ACTION not in by_id[i][1].ambiguities]


# ----------------------------------------------------------------------------- helpers

_ACTION_FOR_CLASS = {
    MessageClass.OPEN: Action.OPEN, MessageClass.ADD: Action.ADD, MessageClass.REDUCE: Action.REDUCE,
    MessageClass.CLOSE: Action.CLOSE, MessageClass.MODIFY: Action.MODIFY,
}
_SERIES_CODES = frozenset(code for _, code in SERIES)
# The classes whose trade action is a CURRENT exit or stop change: the only ones a bot-held idea may be
# carried on (follow_confirmed_positions). A recap or a stop-triggered report stays RETROSPECTIVE.
# EXIT_ANNOUNCEMENT is not one of them: a past-tense exit never acts on a bot-held lot of a stated-closed
# idea (R5; the classification already keeps such a report RETROSPECTIVE).
_FOLLOW_CLASSES = frozenset({MessageClass.CLOSE, MessageClass.REDUCE, MessageClass.MODIFY})
_FOLLOW_ACTIONS = frozenset({Action.CLOSE, Action.REDUCE, Action.MODIFY})
# R3's ambiguity code: the gateway holds the opening (SOURCE_AMBIGUITIES) like any other ambiguity.
CONFIRMED_POSITION_OF_STATED_CLOSED_IDEA = "CONFIRMED_POSITION_OF_STATED_CLOSED_IDEA"
# Two or more lots the bot holds of ideas the publisher stated closed, on one asset and side: R1 and R4
# cannot tell which lot an exit or stop change means, and R3 holds every opening there. Held until a
# person resolves the lots (docs/RUNTIME.md, "Confirmed positions"; scripts/check_confirmed_positions.py).
MULTIPLE_CONFIRMED_POSITIONS_OF_STATED_CLOSED_IDEAS = "MULTIPLE_CONFIRMED_POSITIONS_OF_STATED_CLOSED_IDEAS"


def _single_contract(ideas: list[IdeaView], held: dict[str, ConfirmedIdea] | None) -> list[IdeaView]:
    """R3 / R4 only: the ideas whose bot-held lot is in a single-contract family (no month or strike
    selection), so a new publisher idea on the same asset is certainly the same contract."""
    return [i for i in ideas if held is not None and held[i.idea_id].single_contract]


def _nothing_held(held: dict[str, ConfirmedIdea] | None, idea_id: str) -> bool:
    """R4: the ledger holds nothing of ``idea_id`` and nothing works for it (no record, or a closed
    or never-filled idea). False when the switch is off."""
    if held is None:
        return False
    pos = held.get(idea_id)
    return pos is None or (pos.quantity == 0 and pos.status in ("CLOSED", "NOT_FILLED"))


def _class_from_action(a: TradeAction) -> MessageClass:
    if a.timing == Timing.HISTORICAL:
        return MessageClass.RETROSPECTIVE
    if a.timing == Timing.CONDITIONAL:
        return MessageClass.CONDITIONAL
    if a.timing in (Timing.COMMENTARY, Timing.UNCERTAIN) or a.action == Action.NO_TRADE:
        return MessageClass.COMMENTARY
    return MessageClass(a.action.value)


def _tense_from_timing(timing: Timing) -> Tense:
    return {Timing.HISTORICAL: Tense.PAST, Timing.CONDITIONAL: Tense.FUTURE}.get(timing, Tense.PRESENT)


def _norm_offsets(raw: str):
    """The map from a raw offset of ``raw`` to the length of ``_normalise`` of the text before it (the
    price readings' clause positions), exact and linear: without an HTML entity ``_normalise`` maps
    character by character except the em dash (one character to three); with an entity each query
    normalises the prefix (the price reader asks at most price_roles.MAX_NUMBERS times)."""
    if "&" in raw:
        # _normalise is additive at a whitespace boundary (an entity never contains whitespace): each answer
        # is the nearest known boundary's plus the normalised piece after it, and every boundary asked is
        # kept, so the price reader's queries in text order cost one pass
        anchors, values = [0], [0]

        def entity_map(p: int) -> int:
            k = bisect.bisect_right(anchors, p) - 1
            v = values[k] + len(_normalise(raw[anchors[k]:p]))
            if p > anchors[k] and raw[p - 1].isspace():
                anchors.insert(k + 1, p)
                values.insert(k + 1, v)
            return v
        return entity_map
    dashes = [i for i, ch in enumerate(raw) if ch == "\u2014"]
    return lambda p: p + 2 * bisect.bisect_left(dashes, p)


def _normalise(text: str) -> str:
    text = html.unescape(text)   # API text may carry HTML entities
    return (text.replace("’", "'").replace("“", '"').replace("”", '"')
            .replace("—", " - ").replace("–", "-").replace(" ", " "))


def _merge_verbs(base, extra):
    """Extension verbs go in front of the built-in entries of the same class and tense."""
    merged = list(base)
    for rx, cls, tense in extra:
        index = next((i for i, (_r2, c, t2) in enumerate(merged) if c == cls and t2 == tense), len(merged))
        merged.insert(index, (rx, cls, tense))
    return merged


def _split_conjunctions(sentence: str, verbs=None) -> list[str]:
    """Cut a sentence before a second action verb so each clause carries one instruction."""
    verbs = VERBS if verbs is None else verbs
    positions = sorted({m.start() for rx, _, _ in verbs for m in rx.finditer(sentence)}
                       | {m.start() for m in INFINITIVE_RE.finditer(sentence)}
                       | {m.start() for m in CANCEL_RE.finditer(sentence)})
    if len(positions) < 2:
        return [sentence]
    first, second = positions[0], positions[1]
    cut = None
    for m in CONJUNCTION.finditer(sentence, first + 1, second + 1):
        cut = m
    if cut is None or cut.start() <= first:
        return [sentence]
    head, tail = sentence[:cut.start()].strip(), sentence[cut.end():].strip()
    return [head, *_split_conjunctions(tail, verbs)] if head and tail else [sentence]


def _named_assets(text: str) -> tuple[str, ...]:
    """Every market a clause names in its own words (series codes and tickers), never a carried one."""
    tickers = list(dict.fromkeys(TICKER_RE.findall(text)))
    tickers += [t for t in dict.fromkeys(BARE_ETF_RE.findall(text)) if t not in tickers]
    return tuple(tickers + _series_named(text))


def _series_named(text: str, *, dollar_sign: bool = True) -> list[str]:
    """The source series a clause names, each code once and in SERIES order: by a bare name (SERIES_RES)
    or, unless ``dollar_sign`` is False, by a dollar sign before an eligible name (CASHTAG_SERIES_NAMES,
    CASHTAG_SERIES_RES)."""
    codes: list[str] = []
    for (rx, code), cashtag in zip(SERIES_RES, CASHTAG_SERIES_RES):
        if code not in codes and (rx.search(text) is not None
                                  or (dollar_sign and cashtag is not None and cashtag.search(text) is not None)):
            codes.append(code)
    return codes


def _unread_dollar_word(text: str) -> bool:
    """The clause holds a dollar sign before a word that no rule reads as a market: not a ticker of one to
    five capitals (TICKER_RE) and not an eligible series name ("$COPPER", "$SILVER", "$ABCDEF", "$gold",
    "$tlt"). A dollar sign before digits ("$61.25") is a price, not a word."""
    for m in _DOLLAR_WORD_RE.finditer(text):
        word = m.group(1)
        if _TICKER_WORD_RE.fullmatch(word) is None and word.lower() not in CASHTAG_SERIES_NAMES:
            return True
    return False


def _asset(text: str) -> tuple[str | None, str | None, str | None]:
    """(asset code, ticker or None, ambiguity or None)."""
    tickers = list(dict.fromkeys(TICKER_RE.findall(text)))
    bare = [t for t in dict.fromkeys(BARE_ETF_RE.findall(text)) if t not in tickers]
    tickers += bare
    series = _series_named(text)
    if len(tickers) > 1:
        return tickers[0], tickers[0], "MULTIPLE_TICKERS_IN_CLAUSE"
    if tickers and series:
        return tickers[0], tickers[0], "MIXED_SERIES_AND_TICKER"
    if tickers:
        return tickers[0], tickers[0], None
    if len(series) > 1:
        return series[0], None, "MULTIPLE_SERIES_IN_CLAUSE"
    if series and _unread_dollar_word(text) and series[0] not in _series_named(text, dollar_sign=False):
        # The series was read only through "$NATGAS", and the clause holds another dollar-sign word that
        # names a market no rule reads ("long $COPPER at ... as $NATGAS fades"): it may name a second
        # market, so the reading is ambiguous and the gateway holds it. Posts without "$NATGAS" never
        # reach this branch (their series all come from bare names), so their reading is unchanged.
        return series[0], None, "MULTIPLE_SERIES_IN_CLAUSE"
    if series:
        return series[0], None, None
    return None, None, None


def _kept_open(context: PointInTimeContext, text: str, cls: MessageClass, asset: str, as_of: datetime) -> str | None:
    """NEGATED EXITS: the idea that main's reading of this negated exit closed in the book, else None. Main read
    the clause's exit verb (class ``cls``, present or past) as a close when it has no fraction and, for a REDUCE
    verb, no partial marker; a close of the one open idea it matched, which main's observe then closed."""
    if _fraction(text) is not None or (cls == MessageClass.REDUCE and PARTIAL_RE.search(text)):
        return None
    matches = context.open_ideas(asset, as_of, _side(text, Action.CLOSE))
    return matches[0].idea_id if len(matches) == 1 else None


def _side(text: str, underlying: Action) -> PositionSide | None:
    long_ = SIDE_LONG_RE.search(text) is not None
    short = SIDE_SHORT_RE.search(text) is not None
    if underlying in (Action.CLOSE, Action.REDUCE) and re.search(r"\bcover(?:ing|ed)?\b", text, re.IGNORECASE):
        return PositionSide.SHORT
    if long_ and not short:
        return PositionSide.LONG
    if short and not long_:
        return PositionSide.SHORT
    return None


def _fraction(text: str) -> str | None:
    m = PCT_OF_RE.search(text)
    if m:
        pct = int(m.group(1))
        return str(pct / 100) if 0 < pct < 100 else None
    for rx, value in FRACTIONS:
        if rx.search(text):
            return value
    return None


def _prices(text: str, underlying: Action | None, *, conditional: bool) -> list[PriceMention]:
    mentions: list[PriceMention] = []
    work = text
    for m in PNL_RE.finditer(work):
        mentions.append(PriceMention(role=PriceRole.PNL_PERCENT, value=m.group(1)))
    work = PNL_RE.sub(lambda m: " " * len(m.group(0)), work)
    work = PCT_OF_RE.sub(lambda m: " " * len(m.group(0)), work)
    work = DATE_RE.sub(lambda m: " " * len(m.group(0)), work)
    for rx, _ in SERIES_RES:   # "S&P 500" is a name, not a level
        work = rx.sub(lambda m: " " * len(m.group(0)), work)
    for m in PRICE_RE.finditer(work):
        value = m.group(1).replace(",", "")
        window = work[max(0, m.start() - WINDOW):m.start()].lower()
        keyword_role = _nearest_role(window, conditional)
        after = AFTER_ROLE_RE.match(work[m.end():m.end() + 12])
        if after is not None and after.group("stop"):
            role = PriceRole.STOP
        elif after is not None and after.group("target"):
            role = PriceRole.TARGET
        elif after is not None and after.group("entry"):
            role = PriceRole.ENTRY if underlying in (Action.OPEN, Action.ADD) else PriceRole.REFERENCE
        elif after is not None and after.group("now") and keyword_role is None:
            role = PriceRole.REFERENCE
        elif keyword_role is not None:
            role = keyword_role
        elif AT_WORD_RE.search(window):
            if conditional:
                role = PriceRole.TRIGGER
            elif underlying in (Action.OPEN, Action.ADD):
                role = PriceRole.ENTRY
            elif underlying in (Action.CLOSE, Action.REDUCE):
                role = PriceRole.EXIT
            else:
                role = PriceRole.REFERENCE
        else:
            role = PriceRole.REFERENCE
        mentions.append(PriceMention(role=role, value=value))
    return mentions


def _nearest_role(window: str, conditional: bool) -> PriceRole | None:
    """The role keyword closest to the number, provided no other number sits between them (that
    keyword belongs to the earlier number). "stop $29.50, target $36" therefore tags 36 as TARGET."""
    candidates: list[tuple[int, PriceRole]] = []
    for rx, role in ((STOP_WORD_RE, PriceRole.STOP), (TARGET_WORD_RE, PriceRole.TARGET),
                     (TRIGGER_WORD_RE, PriceRole.TRIGGER)):
        if role == PriceRole.TRIGGER and not conditional:
            continue
        for m in rx.finditer(window):
            if not re.search(r"\d", window[m.end():]):
                candidates.append((m.start(), role))
    return max(candidates)[1] if candidates else None


def _price(c: Classification, role: PriceRole) -> str | None:
    return next((p.value for p in c.prices if p.role == role), None)
