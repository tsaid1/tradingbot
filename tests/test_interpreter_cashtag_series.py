"""A market written as a dollar sign before a one-word series name of six letters or more ("$NATGAS",
"$natgas", "$Silver") reads as that series, exactly as the bare name does. Dollar-sign tokens of one to
five letters keep their reading as tickers, longer unrelated symbols name no market, and a fund named in
the same clause holds the action (MIXED_SERIES_AND_TICKER). The change reads the market only: numbers,
verbs and clause splits are as before, and natural gas stays an unmapped source series. Invented posts
only, with round invented prices."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tradingbot.event_models import PriceBasis, Timing
from tradingbot.models import Action, AssetClass, MockPolicy, PositionSide
from tradingbot.source_events import Provenance, SourcePost
from tradingbot.tkl_interpreter import MessageClass, PriceRole, TklInterpreter, _named_assets
from tradingbot.validator import gate_action

T0 = datetime(2026, 11, 5, 14, 30, tzinfo=UTC)
LEVELS = "at 61.25. Stop 58.75. Target 66.50."
NATGAS_LEVELS = [(PriceRole.ENTRY, "61.25"), (PriceRole.STOP, "58.75"), (PriceRole.TARGET, "66.50")]
OPEN_NATGAS = "We are now long $NATGAS at 61.25. Stop 58.75."


def post(sid: str, text: str, minutes: int = 0) -> SourcePost:
    t = T0 + timedelta(minutes=minutes)
    return SourcePost(source_id=sid, post_id=f"{sid}-v1", revision=1, author_id="A", verified_author=True,
                      text=text, text_complete=True, published_at=t, received_at=t,
                      provenance=Provenance.SYNTHETIC)


def trading(interpreted):
    """(classification, action) of every clause that is not commentary."""
    return [(c, a) for c, a in zip(interpreted.classifications, interpreted.parsed.actions)
            if a.action != Action.NO_TRADE]


def only_action(text: str):
    found = trading(TklInterpreter().interpret(post("p1", text)))
    assert len(found) == 1, found
    return found[0]


def after_opening(*texts: str, opening: str = OPEN_NATGAS):
    """Ingest ``opening`` (and every text but the last), then read the last text."""
    it = TklInterpreter()
    it.ingest(post("p1", opening))
    for n, text in enumerate(texts[:-1], start=1):
        it.ingest(post(f"p{n + 1}", text, minutes=n))
    return it, it.interpret(post("last", texts[-1], minutes=len(texts)))


def held(action) -> list[str]:
    decision = gate_action(action, T0, None, MockPolicy(), None, now=T0)
    assert decision.status == "HOLD"
    return decision.reasons


# ----------------------------------------------------------------------------- the eight probe posts

@pytest.mark.parametrize("text, market", [
    pytest.param(f"We are now long natgas {LEVELS}", "NATGAS", id="1 bare six-letter name"),
    pytest.param(f"We are now long $NATGAS {LEVELS}", "NATGAS", id="2 dollar sign, capitals"),
    pytest.param(f"We are now long $natgas {LEVELS}", "NATGAS", id="3 dollar sign, lower case"),
    pytest.param(f"We are now long natural gas {LEVELS}", "NATGAS", id="4 two words"),
    pytest.param("We are now long $SPX at 41,250. Stop 40,750. Target 42,500.", "SPX", id="5 three-letter control"),
    pytest.param("We are now long $GOLD at 18,250. Stop 17,750. Target 19,500.", "GOLD", id="6 four-letter control"),
    pytest.param("We are now long $SILVER at 912.50. Stop 887.50. Target 965.00.", "SILVER", id="8 another series"),
])
def test_probe_posts_read_the_market_the_post_names(text, market):
    c, a = only_action(text)
    assert (c.message_class, c.asset, c.side, c.ambiguities) == (MessageClass.OPEN, market, PositionSide.LONG, [])
    assert a.source_market_symbol == market and a.instrument is None and a.price_basis == PriceBasis.SOURCE_SERIES


def test_probe_post_with_the_fund_in_brackets_is_held_not_given_the_fund_silently():
    c, a = only_action("We are now long $NATGAS at 61.25 (like $UNG). Stop 58.75.")
    assert c.asset == "UNG" and c.ambiguities == ["MIXED_SERIES_AND_TICKER"]
    assert held(a) == ["SOURCE_AMBIGUITIES", "MIXED_SERIES_AND_TICKER"]


def test_dollar_sign_name_reads_exactly_as_the_bare_name_numbers_included():
    bare = TklInterpreter().interpret(post("p1", f"We are now long natgas {LEVELS}"))
    tagged = TklInterpreter().interpret(post("p1", f"We are now long $NATGAS {LEVELS}"))
    c, a = tagged.classifications[0], tagged.parsed.actions[0]
    assert [(p.role, p.value) for p in c.prices] == NATGAS_LEVELS
    assert (a.entry_reference, a.stop_price, a.target_price) == ("61.25", "58.75", "66.50")
    assert a.explicit_instruction and a.timing == Timing.CURRENT
    strip = {"clause", "evidence"}
    assert [x.model_dump(exclude=strip) for x in tagged.classifications] == \
        [x.model_dump(exclude=strip) for x in bare.classifications]
    assert [x.model_dump(exclude=strip) for x in tagged.parsed.actions] == \
        [x.model_dump(exclude=strip) for x in bare.parsed.actions]


def test_an_opening_on_a_dollar_sign_series_has_no_orderable_instrument_and_is_held():
    _, a = only_action(f"We are now long $NATGAS {LEVELS}")
    assert a.instrument is None
    assert held(a) == ["ORDERABLE_INSTRUMENT_MISSING"]


# ----------------------------------------------------------------------------- case and punctuation

@pytest.mark.parametrize("token", ["$NatGas", "$nAtGaS", "$Natgas", "$NATgas"])
def test_mixed_case_dollar_sign_names_read_as_natural_gas(token):
    c, _ = only_action(f"We are now long {token} {LEVELS}")
    assert (c.asset, c.ambiguities) == ("NATGAS", [])


@pytest.mark.parametrize("text", [
    pytest.param("We are now long $NATGAS, at 61.25. Stop 58.75.", id="comma after"),
    pytest.param("We are now long $NATGAS. Entry 61.25, stop 58.75.", id="full stop after"),
    pytest.param("We are now long $NATGAS's front month at 61.25. Stop 58.75.", id="possessive"),
    pytest.param("We are now long ($NATGAS) at 61.25. Stop 58.75.", id="in brackets"),
    pytest.param("We are now long $NATGAS: entry 61.25, stop 58.75.", id="colon after"),
    pytest.param("We are now long $NATGAS! Entry 61.25, stop 58.75.", id="exclamation after"),
])
def test_punctuation_after_the_name_keeps_the_reading(text):
    c, _ = only_action(text)
    assert (c.message_class, c.asset, c.ambiguities) == (MessageClass.OPEN, "NATGAS", [])
    assert {p.role: p.value for p in c.prices} == {PriceRole.ENTRY: "61.25", PriceRole.STOP: "58.75"}


def test_name_at_the_start_of_a_post():
    c, _ = only_action("$NATGAS: we are now long at 61.25. Stop 58.75.")
    assert (c.asset, c.ambiguities) == ("NATGAS", [])


@pytest.mark.parametrize("text", ["We are now long at 61.25 in $NATGAS", "We are now long at 61.25 in $NATGAS."])
def test_name_at_the_end_of_a_post(text):
    c, _ = only_action(text)
    assert (c.asset, c.ambiguities) == ("NATGAS", [])
    assert [(p.role, p.value) for p in c.prices] == [(PriceRole.ENTRY, "61.25")]


# ----------------------------------------------------------------------------- what keeps main's reading

# (token, market, instrument symbol and class or None, ambiguities): main's reading of each, pinned.
SHORT_TOKENS = [
    ("$DOW", "DOW", ("DOW", AssetClass.EQUITY), []),       # a company, not the Dow Jones index (DJI)
    ("$OIL", "OIL", ("OIL", AssetClass.EQUITY), []),       # a ticker, not crude oil (WTI)
    ("$GOLD", "GOLD", None, []),
    ("$SPX", "SPX", None, []),
    ("$BTC", "BTC", None, []),
    ("$WTI", "WTI", None, []),
    ("$VIX", "VIX", None, []),
    ("$ETH", "ETH", None, []),
    ("$BRENT", "BRENT", None, []),
    ("$gold", None, None, ["ASSET_UNRESOLVED"]),          # lower case: no ticker, and too short for a series
    ("$NAT GAS", "NAT", ("NAT", AssetClass.EQUITY), []),   # a three-letter ticker, then a word
    ("$UNG", "UNG", ("UNG", AssetClass.ETF), []),
]


@pytest.mark.parametrize("token, market, instrument, ambiguities", SHORT_TOKENS, ids=[t[0] for t in SHORT_TOKENS])
def test_dollar_sign_tokens_of_one_to_five_letters_keep_main_reading(token, market, instrument, ambiguities):
    c, a = only_action(f"We are now long {token} at 0.0425. Stop 0.0375.")
    assert (c.asset, c.ambiguities) == (market, ambiguities)
    assert (None if a.instrument is None else (a.instrument.symbol, a.instrument.asset_class)) == instrument
    assert [(p.role, p.value) for p in c.prices] == [(PriceRole.ENTRY, "0.0425"), (PriceRole.STOP, "0.0375")]


@pytest.mark.parametrize("token", [
    "$ABCDEF", "$NATURE", "$SILVERS", "$GOLDEN", "$COPPERY", "$BITCOINS",
    "$NATGASX", "$NATGAS2", "$NATGAS_1", "abc$NATGAS", "$$NATGAS", "$natural gas", "$NATURALGAS",
])
def test_unrelated_or_longer_symbols_name_no_market(token):
    c, a = only_action(f"We are now long {token} at 61.25. Stop 58.75.")
    assert c.asset is None and a.source_market_symbol is None and a.instrument is None
    assert c.ambiguities == ["ASSET_UNRESOLVED"]
    assert held(a) == ["NOT_EXPLICITLY_AUTHORITATIVE"]


@pytest.mark.parametrize("token, market", [
    ("$SILVER", "SILVER"), ("$COPPER", "COPPER"), ("$BITCOIN", "BTC"), ("$ETHEREUM", "ETH"),
    ("$NASDAQ", "NDX"), ("$RUSSELL", "RTY"), ("$Bitcoin", "BTC"),
])
def test_other_long_series_names_after_a_dollar_sign_read_as_their_series(token, market):
    c, a = only_action(f"We are now long {token} at 0.0425. Stop 0.0375.")
    assert (c.asset, c.ambiguities) == (market, [])
    assert a.instrument is None and a.price_basis == PriceBasis.SOURCE_SERIES


def test_a_number_after_the_name_is_read_as_on_main():
    # The price guard that blanks "russell 2000" as a name is unchanged: after a dollar sign the number
    # keeps main's reading (a reference that reaches no order), while the market is now read.
    c, a = only_action("We are now long $RUSSELL 2000 at 91,250. Stop 88,750.")
    assert c.asset == "RTY"
    assert [(p.role, p.value) for p in c.prices] == [
        (PriceRole.REFERENCE, "2000"), (PriceRole.ENTRY, "91250"), (PriceRole.STOP, "88750")]
    assert (a.entry_reference, a.stop_price) == ("91250", "88750")


@pytest.mark.parametrize("text", [
    pytest.param("Buying $NATGAS at 61.25. Stop 58.75.", id="buying"),
    pytest.param("Long $NATGAS at 61.25. Stop 58.75.", id="headline"),
])
def test_verb_phrases_that_hold_a_market_are_unchanged(text):
    # The fix reads the market only. A verb phrase with the market inside it (ASSET_TOKEN) still accepts
    # a ticker of one to five capitals or a bare name, so these stay commentary as on main.
    got = TklInterpreter().interpret(post("p1", text))
    assert trading(got) == []
    assert [c.asset for c in got.classifications] == ["NATGAS", "NATGAS"]


# ----------------------------------------------------------------------------- a fund named nearby

@pytest.mark.parametrize("text", [
    pytest.param("We are now long $NATGAS at 61.25 (like $UNG). Stop 58.75.", id="fund in brackets after"),
    pytest.param("We are now long $NATGAS ($UNG) at 61.25. Stop 58.75.", id="fund in brackets beside"),
    pytest.param("Like $UNG, we are now long $NATGAS at 61.25. Stop 58.75.", id="fund first"),
    pytest.param("We are now long $NATGAS at 61.25, not $UNG. Stop 58.75.", id="series first"),
    pytest.param("We are now long $NATGAS at 61.25 (like UNG). Stop 58.75.", id="fund without dollar sign"),
    pytest.param("We are now long $UNG at 0.3125 as a $NATGAS trade. Stop 0.2875.", id="fund trade naming series"),
])
def test_series_and_fund_in_one_clause_hold_the_action(text):
    c, a = only_action(text)
    assert c.asset == "UNG" and c.ambiguities == ["MIXED_SERIES_AND_TICKER"]
    assert held(a) == ["SOURCE_AMBIGUITIES", "MIXED_SERIES_AND_TICKER"]


def test_series_and_fund_in_one_clause_read_as_for_the_bare_name():
    bare = TklInterpreter().interpret(post("p1", "We are now long natgas at 61.25 (like $UNG). Stop 58.75."))
    tagged = TklInterpreter().interpret(post("p1", "We are now long $NATGAS at 61.25 (like $UNG). Stop 58.75."))
    strip = {"clause", "evidence"}
    assert [x.model_dump(exclude=strip) for x in tagged.parsed.actions] == \
        [x.model_dump(exclude=strip) for x in bare.parsed.actions]


def test_fund_in_a_later_sentence_leaves_the_opening_on_the_series():
    got = TklInterpreter().interpret(post("p1", "We are now long $NATGAS at 61.25. Stop 58.75. $UNG holds the same market."))
    (c, a), = trading(got)
    assert (c.message_class, c.asset, c.ambiguities) == (MessageClass.OPEN, "NATGAS", [])
    assert a.instrument is None and a.source_market_symbol == "NATGAS"
    assert [x.asset for x in got.classifications] == ["NATGAS", "UNG"]


def test_fund_in_an_earlier_sentence_is_not_carried_into_the_opening():
    got = TklInterpreter().interpret(post("p1", "$UNG lagged this week. We are now long $NATGAS at 61.25. Stop 58.75."))
    (c, a), = trading(got)
    assert (c.message_class, c.asset, c.ambiguities) == (MessageClass.OPEN, "NATGAS", [])
    assert a.instrument is None


def test_fund_in_another_clause_of_the_same_sentence_keeps_each_market():
    got = TklInterpreter().interpret(post("p1", "We are now long $NATGAS at 61.25 and selling half of our $UNG at 0.3125."))
    (c1, _), (c2, _) = trading(got)
    assert (c1.message_class, c1.asset, c1.ambiguities) == (MessageClass.OPEN, "NATGAS", [])
    assert (c2.message_class, c2.asset) == (MessageClass.REDUCE, "UNG")


# ----------------------------------------------------------------------------- several series in one clause

def test_two_series_by_dollar_sign_in_one_clause_are_ambiguous():
    c, _ = only_action("We are now long $NATGAS and $SILVER at 18,250. Stop 17,750.")
    assert c.ambiguities == ["MULTIPLE_SERIES_IN_CLAUSE"]


def test_a_series_by_dollar_sign_and_another_by_name_are_ambiguous_as_two_bare_names_are():
    tagged, _ = only_action("We are now long $SILVER and gold at 18,250. Stop 17,750.")
    bare, _ = only_action("We are now long silver and gold at 18,250. Stop 17,750.")
    assert (tagged.asset, tagged.ambiguities) == (bare.asset, bare.ambiguities) == ("GOLD", ["MULTIPLE_SERIES_IN_CLAUSE"])


def test_the_dollar_sign_name_and_the_words_for_one_series_count_once():
    c, _ = only_action("We are now long $NATGAS (natural gas) at 61.25. Stop 58.75.")
    assert (c.asset, c.ambiguities) == ("NATGAS", [])


def test_the_markets_a_clause_names_include_a_dollar_sign_series():
    assert _named_assets("We are now long $NATGAS at 61.25 (like $UNG).") == ("UNG", "NATGAS")
    assert _named_assets("We are now long $BITCOIN and $natgas.") == ("NATGAS", "BTC")
    assert _named_assets("We are now long $NATGASX and $ABCDEF.") == ()
    assert _named_assets("We are now long $GOLD.") == ("GOLD",)


# ----------------------------------------------------------------------------- exits, stop changes, carried markets

def test_closing_a_dollar_sign_series_idea_refers_to_it():
    it, got = after_opening("Closing our $NATGAS long at 64.25.")
    (c, a), = trading(got)
    assert (c.message_class, c.asset, c.side, c.idea_reference, c.ambiguities) == \
        (MessageClass.CLOSE, "NATGAS", PositionSide.LONG, "p1:a1", [])
    assert (a.action, a.timing, a.idea_reference) == (Action.CLOSE, Timing.CURRENT, "p1:a1")
    assert [(p.role, p.value) for p in c.prices] == [(PriceRole.EXIT, "64.25")]
    it.observe(post("last", "Closing our $NATGAS long at 64.25.", minutes=1), got)
    assert it.context.open_ideas("NATGAS", T0 + timedelta(minutes=2)) == []


def test_raising_the_stop_on_a_dollar_sign_series_idea_refers_to_it():
    _, got = after_opening("Raising the stop on $NATGAS to 59.50.")
    (c, a), = trading(got)
    assert (c.message_class, c.asset, c.idea_reference, c.ambiguities) == (MessageClass.MODIFY, "NATGAS", "p1:a1", [])
    assert (a.action, a.stop_price, a.idea_reference) == (Action.MODIFY, "59.50", "p1:a1")


def test_selling_half_of_a_dollar_sign_series_idea_refers_to_it():
    _, got = after_opening("Selling half of our $NATGAS long at 64.25.")
    (c, a), = trading(got)
    assert (c.message_class, c.asset, c.idea_reference, a.close_fraction) == (MessageClass.REDUCE, "NATGAS", "p1:a1", "0.5")


def test_a_past_tense_exit_on_a_dollar_sign_series_idea_is_an_exit_announcement_as_for_the_bare_name():
    _, got = after_opening("We have closed our $NATGAS long at 64.25.")
    (c, a), = trading(got)
    assert (c.message_class, c.exit_kind, c.idea_reference) == (MessageClass.EXIT_ANNOUNCEMENT, "announcement", "p1:a1")
    assert a.timing == Timing.CURRENT and held(a) == ["ORDERABLE_INSTRUMENT_MISSING"]
    _, bare = after_opening("We have closed our natgas long at 64.25.", opening="We are now long natgas at 61.25. Stop 58.75.")
    assert bare.classifications[0].message_class == MessageClass.EXIT_ANNOUNCEMENT


@pytest.mark.parametrize("opening, exit_text", [
    pytest.param(OPEN_NATGAS, "Closing our natural gas long at 64.25.", id="opened with dollar sign, closed by name"),
    pytest.param("We are now long natgas at 61.25. Stop 58.75.", "Closing our $NATGAS long at 64.25.",
                 id="opened by name, closed with dollar sign"),
])
def test_bare_name_and_dollar_sign_name_refer_to_the_same_idea(opening, exit_text):
    _, got = after_opening(exit_text, opening=opening)
    (c, _), = trading(got)
    assert (c.message_class, c.asset, c.idea_reference, c.ambiguities) == (MessageClass.CLOSE, "NATGAS", "p1:a1", [])


def test_a_conditional_exit_on_a_dollar_sign_series_records_its_intent():
    it, got = after_opening("If $NATGAS closes below 59.75 we will exit.")
    (c, a), = trading(got)
    assert (c.message_class, c.asset, a.timing) == (MessageClass.CONDITIONAL, "NATGAS", Timing.CONDITIONAL)
    it.observe(post("last", "If $NATGAS closes below 59.75 we will exit.", minutes=1), got)
    assert len(it.context.pending_intents("NATGAS", T0 + timedelta(minutes=2))) == 1


def test_a_later_clause_without_a_market_carries_the_dollar_sign_series():
    _, got = after_opening("$NATGAS update. Raising the stop to 59.50.")
    assert [c.asset for c in got.classifications] == ["NATGAS", "NATGAS"]
    (c, a), = trading(got)
    assert (c.message_class, c.idea_reference, a.stop_price, c.ambiguities) == (MessageClass.MODIFY, "p1:a1", "59.50", [])


def test_the_dollar_sign_series_replaces_an_earlier_market_for_the_clauses_after_it():
    _, got = after_opening("We are now long $TLT at 512.50. Stop 497.50.",
                           "Closing our $TLT long at 525. $NATGAS: raising the stop to 59.50.")
    (close, _), (modify, a) = trading(got)
    assert (close.message_class, close.asset, close.idea_reference) == (MessageClass.CLOSE, "TLT", "p2:a1")
    assert (modify.message_class, modify.asset, modify.idea_reference) == (MessageClass.MODIFY, "NATGAS", "p1:a1")
    assert a.stop_price == "59.50" and a.instrument is None


def test_a_post_without_a_market_does_not_inherit_the_series_of_an_earlier_post():
    _, got = after_opening("Raising the stop to 59.50.")
    (c, _), = trading(got)
    assert c.asset is None and c.ambiguities == ["ASSET_UNRESOLVED"]
