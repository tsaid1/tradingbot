"""A dollar sign before "natgas", in any case ("$NATGAS", "$natgas", "$NatGas"), reads as natural gas,
exactly as the bare name does. Natural gas only: every other series name after a dollar sign
("$SILVER", "$BITCOIN", "$NASDAQ", ...) keeps main's reading (no market), dollar-sign tokens of one to
five letters keep their reading as tickers, longer unrelated symbols name no market, and a fund named in
the same clause holds the action (MIXED_SERIES_AND_TICKER). The change reads the market only: numbers,
verbs and clause splits are as before, and the shipped mapping has no natural gas entry. Known
consequences and known wrong readings kept from main are pinned at the end. Invented posts only, with
price levels far outside any real range."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from runtime_harness import MAPPING, Runtime
from runtime_harness import post as runtime_post

from tradingbot import tkl_interpreter as TI
from tradingbot.event_models import PriceBasis, Timing
from tradingbot.models import Action, AssetClass, MockPolicy, PositionSide
from tradingbot.runtime.mapping import UNSUPPORTED_INSTRUMENT_MAPPING, MappingPolicy
from tradingbot.source_events import Provenance, SourcePost
from tradingbot.tkl_interpreter import (
    POSSIBLY_NOT_OWN_ACTION,
    MessageClass,
    PriceRole,
    TklInterpreter,
    _named_assets,
)
from tradingbot.validator import gate_action

T0 = datetime(2026, 11, 5, 14, 30, tzinfo=UTC)
LEVELS = "at 61.25. Stop 58.75. Target 66.50."
NATGAS_LEVELS = [(PriceRole.ENTRY, "61.25"), (PriceRole.STOP, "58.75"), (PriceRole.TARGET, "66.50")]
OPEN_NATGAS = "We are now long $NATGAS at 61.25. Stop 58.75."
OPEN_BARE = "We are now long natgas at 61.25. Stop 58.75."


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


def after_opening(*texts: str, opening: str = OPEN_NATGAS, hold: bool = False):
    """Ingest ``opening`` (and every text but the last), then read the last text."""
    it = TklInterpreter(hold_possibly_not_own_entries=hold)
    it.ingest(post("p1", opening))
    for n, text in enumerate(texts[:-1], start=1):
        it.ingest(post(f"p{n + 1}", text, minutes=n))
    return it, it.interpret(post("last", texts[-1], minutes=len(texts)))


def held(action) -> list[str]:
    decision = gate_action(action, T0, None, MockPolicy(), None, now=T0)
    assert decision.status == "HOLD"
    return decision.reasons


def book(it) -> list[tuple[str, PositionSide, bool]]:
    """(market, side, still open) of every idea in the publisher's book."""
    return sorted((i.asset, i.side, i.closed_at is None) for i in it.context.ideas.values())


# ----------------------------------------------------------------------------- the rule's scope

def test_only_natural_gas_may_follow_a_dollar_sign():
    assert TI.CASHTAG_SERIES_NAMES == frozenset({"natgas"})
    assert len(TI.CASHTAG_SERIES_RES) == len(TI.SERIES)
    eligible = [(name, code) for (name, code), rx in zip(TI.SERIES, TI.CASHTAG_SERIES_RES) if rx is not None]
    assert eligible == [("natgas", "NATGAS")]


def test_the_shipped_mapping_has_no_natural_gas_entry():
    # docs/SPRINT_1_2A_TKL_INTERPRETER.md cites this test: an action the rule reads as NATGAS has no
    # mapping entry to become an order through, so it holds as any unmapped family does.
    # TRIP-WIRE: a natural gas vehicle may be added to the mapping only after these are revisited:
    # - market reports read as exits that close the idea;
    # - carried markets: a $NATGAS mention, held or not, carried to a later market-less instruction
    #   ("$COPPER and $NATGAS diverging. We are now long at ...", "$TLT is fine. $NATGAS looks heavy.
    #   Raising the stop to ..."), which would order natural gas on another market's instruction;
    # - the other-symbol clause ("$COPPER ... $NATGAS" in one clause): held by its ambiguity whatever the
    #   mapping says, but its opening is recorded in the book as a natural gas idea;
    # - the verb phrases left as commentary ("Buying $NATGAS at ...", "Cutting our $NATGAS long").
    # The market reports and the carried markets are held today only because NATGAS cannot order.
    policy = MappingPolicy.from_toml(MAPPING)   # config/instrument_mapping.toml, the shipped file
    # The policy keys each entry by the source asset it maps (the interpreter's code), whatever its name.
    assert [e.source_asset for e in policy.entries.values() if e.source_asset.removesuffix(".OPT") == "NATGAS"] == []
    assert "NATGAS" not in policy.executable_assets


@pytest.mark.parametrize("text", [OPEN_NATGAS, OPEN_BARE], ids=["dollar sign", "bare name"])
def test_a_natural_gas_opening_through_the_runtime_is_held_as_unmapped(tmp_path, text):
    # The runtime path with the shipped mapping (interpreter, mapping policy, gateway; simulated broker):
    # "$NATGAS" now reaches the mapping as NATGAS and holds exactly as the bare name does on main, with
    # the runtime's hold for an unmapped family. Nothing reaches the broker.
    rt = Runtime(tmp_path, [runtime_post("1", 0, text)], mapping_file=MAPPING)
    rt.step()
    [a] = rt.actions()
    assert (a["asset"], a["status"], a["mapping_status"], a["order_ref"]) == ("NATGAS", "HOLD", "UNSUPPORTED", None)
    assert a["reasons"] == ["SOURCE_AMBIGUITIES", UNSUPPORTED_INSTRUMENT_MAPPING, "MAPPING_SOURCE_ASSET_NOT_MAPPED"]
    assert rt.broker.submit_calls == 0 and rt.service.coordinator.store.intents() == []


# ----------------------------------------------------------------------------- the eight probe posts

@pytest.mark.parametrize("text, market", [
    pytest.param(f"We are now long natgas {LEVELS}", "NATGAS", id="1 bare six-letter name"),
    pytest.param(f"We are now long $NATGAS {LEVELS}", "NATGAS", id="2 dollar sign, capitals"),
    pytest.param(f"We are now long $natgas {LEVELS}", "NATGAS", id="3 dollar sign, lower case"),
    pytest.param(f"We are now long natural gas {LEVELS}", "NATGAS", id="4 two words"),
    pytest.param("We are now long $SPX at 41,250. Stop 40,750. Target 42,500.", "SPX", id="5 three-letter control"),
    pytest.param("We are now long $GOLD at 18,250. Stop 17,750. Target 19,500.", "GOLD", id="6 four-letter control"),
])
def test_probe_posts_read_the_market_the_post_names(text, market):
    c, a = only_action(text)
    assert (c.message_class, c.asset, c.side, c.ambiguities) == (MessageClass.OPEN, market, PositionSide.LONG, [])
    assert a.source_market_symbol == market and a.instrument is None and a.price_basis == PriceBasis.SOURCE_SERIES


def test_probe_post_with_the_fund_in_brackets_is_held_not_given_the_fund_silently():
    c, a = only_action("We are now long $NATGAS at 61.25 (like $UNG). Stop 58.75.")
    assert c.asset == "UNG" and c.ambiguities == ["MIXED_SERIES_AND_TICKER"]
    assert held(a) == ["SOURCE_AMBIGUITIES", "MIXED_SERIES_AND_TICKER"]


def test_probe_post_on_silver_after_a_dollar_sign_keeps_main_reading_no_market():
    c, a = only_action("We are now long $SILVER at 912.50. Stop 887.50. Target 965.00.")
    assert (c.message_class, c.asset, c.ambiguities) == (MessageClass.OPEN, None, ["ASSET_UNRESOLVED"])
    assert held(a) == ["NOT_EXPLICITLY_AUTHORITATIVE"]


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
    ("$GOLD", "GOLD", None, []),                           # the ticker equals the series code
    ("$SPX", "SPX", None, []),
    ("$BTC", "BTC", None, []),
    ("$WTI", "WTI", None, []),
    ("$VIX", "VIX", None, []),
    ("$ETH", "ETH", None, []),
    ("$BRENT", "BRENT", None, []),
    ("$gold", None, None, ["ASSET_UNRESOLVED"]),          # lower case: no ticker, and only natgas may follow "$"
    ("$oil", None, None, ["ASSET_UNRESOLVED"]),
    ("$UNG", "UNG", ("UNG", AssetClass.ETF), []),
]


@pytest.mark.parametrize("token, market, instrument, ambiguities", SHORT_TOKENS, ids=[t[0] for t in SHORT_TOKENS])
def test_dollar_sign_tokens_of_one_to_five_letters_keep_main_reading(token, market, instrument, ambiguities):
    c, a = only_action(f"We are now long {token} at 0.0425. Stop 0.0375.")
    assert (c.asset, c.ambiguities) == (market, ambiguities)
    assert (None if a.instrument is None else (a.instrument.symbol, a.instrument.asset_class)) == instrument
    assert [(p.role, p.value) for p in c.prices] == [(PriceRole.ENTRY, "0.0425"), (PriceRole.STOP, "0.0375")]


@pytest.mark.parametrize("token", [
    "$SILVER", "$silver", "$COPPER", "$BITCOIN", "$Bitcoin", "$ETHEREUM", "$NASDAQ", "$RUSSELL",
])
def test_other_series_names_after_a_dollar_sign_keep_main_reading_no_market(token):
    c, a = only_action(f"We are now long {token} at 0.0425. Stop 0.0375.")
    assert c.asset is None and a.source_market_symbol is None and a.instrument is None
    assert c.ambiguities == ["ASSET_UNRESOLVED"]
    assert held(a) == ["NOT_EXPLICITLY_AUTHORITATIVE"]


@pytest.mark.parametrize("token", [
    "$ABCDEF", "$NATURE", "$SILVERS", "$GOLDEN", "$COPPERY", "$BITCOINS",
    "$NATGASX", "$NATGAS2", "$NATGAS_1", "abc$NATGAS", "$$NATGAS", "$natural gas", "$NATURALGAS",
])
def test_unrelated_or_longer_symbols_name_no_market(token):
    c, a = only_action(f"We are now long {token} at 61.25. Stop 58.75.")
    assert c.asset is None and a.source_market_symbol is None and a.instrument is None
    assert c.ambiguities == ["ASSET_UNRESOLVED"]
    assert held(a) == ["NOT_EXPLICITLY_AUTHORITATIVE"]


@pytest.mark.parametrize("opening, change, stop", [
    pytest.param("We are now long $RUSSELL at 91,250. Stop 88,750.", "Raising the stop on $RUSSELL 2000 to 89,500.",
                 "2000", id="russell 2000"),
    pytest.param("We are now long $NASDAQ at 912,500. Stop 887,500.", "New stop on $NASDAQ 100: 900,000.",
                 "100", id="nasdaq 100"),
])
def test_an_index_name_with_its_number_after_a_dollar_sign_reads_as_on_main(opening, change, stop):
    # No market is read, so the index number is never attached to an RTY or NDX idea. As on main, the
    # unresolved stop change still carries it as its stop, and the gateway holds that change.
    it = TklInterpreter()
    first = it.ingest(post("p1", opening))
    got = it.ingest(post("p2", change, minutes=1))
    assert [c.asset for c in first.classifications + got.classifications] == [None, None]
    (c, a), = trading(got)
    assert (c.message_class, c.idea_reference, c.ambiguities) == (MessageClass.MODIFY, None, ["ASSET_UNRESOLVED"])
    assert a.stop_price == stop and held(a) == ["NOT_EXPLICITLY_AUTHORITATIVE"]
    assert book(it) == []


@pytest.mark.parametrize("opening, text", [
    pytest.param(OPEN_NATGAS, "Buying $NATGAS at 61.25. Stop 58.75.", id="buying"),
    pytest.param(OPEN_NATGAS, "Long $NATGAS at 61.25. Stop 58.75.", id="headline"),
    pytest.param(OPEN_NATGAS, "Moving our $NATGAS stop to 59.50.", id="moving our stop"),
    pytest.param(OPEN_NATGAS, "Cutting our $NATGAS long.", id="cutting our long"),
    pytest.param(OPEN_BARE, "Moving our natgas stop to 59.50.", id="moving our stop, bare name control"),
])
def test_verb_phrases_that_hold_a_market_are_unchanged(opening, text):
    # The fix reads the market only. A verb phrase with the market inside it still takes what it took on
    # main: ASSET_TOKEN ("buying X", "long X at", "cutting our X long") a ticker of one to five capitals or
    # a bare name, and the slot of the stop-change verb ("moving our X stop") a ticker of one to five
    # capitals only, so the bare name is commentary there too. These stay commentary, even with the idea
    # open. Widening them is a separate change.
    _, got = after_opening(text, opening=opening)
    assert trading(got) == []
    assert {c.asset for c in got.classifications} == {"NATGAS"}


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


# ----------------------------------------------------------------------------- several markets in one clause

def test_the_dollar_sign_name_and_the_words_for_one_series_count_once():
    c, _ = only_action("We are now long $NATGAS (natural gas) at 61.25. Stop 58.75.")
    assert (c.asset, c.ambiguities) == ("NATGAS", [])


def test_natural_gas_by_dollar_sign_and_another_series_by_name_are_ambiguous_as_two_bare_names_are():
    tagged, _ = only_action("We are now long $NATGAS and gold at 18,250. Stop 17,750.")
    bare, _ = only_action("We are now long natgas and gold at 18,250. Stop 17,750.")
    assert (tagged.asset, tagged.ambiguities) == (bare.asset, bare.ambiguities) == ("NATGAS", ["MULTIPLE_SERIES_IN_CLAUSE"])


@pytest.mark.parametrize("text", [
    pytest.param("We are now long $COPPER at 912.50 as $NATGAS fades.", id="copper opening, natural gas mentioned"),
    pytest.param("We are now long $NATGAS at 61.25 as $SILVER fades.", id="silver"),
    pytest.param("We are now long $NATGAS and $SILVER at 18,250. Stop 17,750.", id="silver, joined by and"),
    pytest.param("We are now long $NATGAS at 61.25 as $ABCDEF fades.", id="unrelated symbol"),
    pytest.param("We are now long $NATGAS at 61.25 as $gold fades.", id="lower-case short word"),
    pytest.param("We are now long $NATGAS at 61.25 as $tlt fades.", id="lower-case ticker"),
    pytest.param("We are now long $NATGAS at 61.25 as $NATGAS2 fades.", id="longer symbol"),
])
def test_natural_gas_by_dollar_sign_beside_another_unread_dollar_sign_word_is_held(text):
    # The clause may name a second market that no rule reads, so the natural gas reading carries
    # MULTIPLE_SERIES_IN_CLAUSE and the gateway holds it. The book still records the opening, under NATGAS.
    it = TklInterpreter()
    got = it.ingest(post("p1", text))
    (c, a), = trading(got)
    assert (c.message_class, c.asset, c.ambiguities) == (MessageClass.OPEN, "NATGAS", ["MULTIPLE_SERIES_IN_CLAUSE"])
    assert held(a) == ["SOURCE_AMBIGUITIES", "MULTIPLE_SERIES_IN_CLAUSE"]
    assert book(it) == [("NATGAS", PositionSide.LONG, True)]


@pytest.mark.parametrize("text, market, ambiguities", [
    pytest.param("We are now long $NATGAS at $61.25. Stop $58.75.", "NATGAS", [], id="dollar prices are not words"),
    pytest.param("We are now long natgas at 61.25 as $SILVER fades.", "NATGAS", [], id="bare name control, as on main"),
    pytest.param("We are now long $NATGAS (natural gas) at 61.25 as $COPPER fades.", "NATGAS", [],
                 id="bare name in the clause too, as on main"),
    pytest.param("We are now long $NATGAS at 61.25 (like $UNG) as $COPPER fades.", "UNG", ["MIXED_SERIES_AND_TICKER"],
                 id="fund in the clause, unchanged"),
])
def test_the_other_dollar_sign_word_rule_leaves_these_readings(text, market, ambiguities):
    c, _ = only_action(text)
    assert (c.asset, c.ambiguities) == (market, ambiguities)


@pytest.mark.parametrize("text", [
    pytest.param("$COPPER and $NATGAS diverging. We are now long at 912.50.", id="both named in commentary"),
    pytest.param("$COPPER\nWe are now long at 912.50 as $NATGAS fades.", id="copper on its own line"),
])
def test_the_other_symbol_hold_does_not_reach_another_clause(text):
    # Known limit (review S-1, run R-F): the hold is on the clause that holds both dollar-sign words. A
    # natural gas reading carried to a later market-less clause, or read in a clause without the other
    # word, opens NATGAS with no ambiguity and records it in the book; main reads no market. Held today
    # only because NATGAS has no orderable instrument (see the trip-wire in the mapping test).
    it = TklInterpreter()
    got = it.ingest(post("p1", text))
    (c, a), = trading(got)
    assert (c.message_class, c.asset, c.ambiguities) == (MessageClass.OPEN, "NATGAS", [])
    assert held(a) == ["ORDERABLE_INSTRUMENT_MISSING"]
    assert book(it) == [("NATGAS", PositionSide.LONG, True)]


def test_the_markets_a_clause_names_include_natural_gas_by_dollar_sign():
    assert _named_assets("We are now long $NATGAS at 61.25 (like $UNG).") == ("UNG", "NATGAS")
    assert _named_assets("We are now long $BITCOIN and $natgas.") == ("NATGAS",)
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


@pytest.mark.parametrize("text", ["We have closed our $NATGAS long at 64.25.", "We are out of $NATGAS at 64.25."])
def test_a_past_tense_exit_on_a_dollar_sign_series_idea_is_an_exit_announcement_as_for_the_bare_name(text):
    _, got = after_opening(text)
    (c, a), = trading(got)
    assert (c.message_class, c.exit_kind, c.idea_reference) == (MessageClass.EXIT_ANNOUNCEMENT, "announcement", "p1:a1")
    assert a.timing == Timing.CURRENT and held(a) == ["ORDERABLE_INSTRUMENT_MISSING"]
    _, bare = after_opening(text.replace("$NATGAS", "natgas"), opening=OPEN_BARE)
    assert bare.classifications[0].message_class == MessageClass.EXIT_ANNOUNCEMENT


@pytest.mark.parametrize("opening, exit_text", [
    pytest.param(OPEN_NATGAS, "Closing our natural gas long at 64.25.", id="opened with dollar sign, closed by name"),
    pytest.param(OPEN_BARE, "Closing our $NATGAS long at 64.25.", id="opened by name, closed with dollar sign"),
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
    # A commentary mention of $NATGAS is carried to the later market-less clauses of its post, as the
    # bare name is on main.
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


def test_a_commentary_mention_takes_a_later_market_less_change_off_an_earlier_ticker():
    # The carried market is the last one named, so a stop change meant for the ticker now goes to natural
    # gas (held here, as no natural gas idea is open), exactly as "natgas looks heavy" does on main.
    _, got = after_opening("$TLT is fine. $NATGAS looks heavy. Raising the stop to 505.",
                           opening="We are now long $TLT at 512.50. Stop 497.50.")
    (c, a), = trading(got)
    assert (c.message_class, c.asset, c.idea_reference, c.ambiguities) == \
        (MessageClass.MODIFY, "NATGAS", None, ["NO_OPEN_IDEA_IN_CONTEXT"])
    assert held(a) == ["SOURCE_AMBIGUITIES", "NO_OPEN_IDEA_IN_CONTEXT"]


def test_a_post_without_a_market_does_not_inherit_the_series_of_an_earlier_post():
    _, got = after_opening("Raising the stop to 59.50.")
    (c, _), = trading(got)
    assert c.asset is None and c.ambiguities == ["ASSET_UNRESOLVED"]


# ----------------------------------------------------------------------------- known consequences, pinned

@pytest.mark.parametrize("opening, report, later_close, kind, message_class", [
    pytest.param(OPEN_NATGAS, "$NATGAS closed 2% higher.", "Closing our $NATGAS long at 64.25.",
                 "announcement", MessageClass.EXIT_ANNOUNCEMENT, id="dollar sign, market report"),
    pytest.param(OPEN_NATGAS, "$NATGAS closed at 61.75 yesterday.", "Closing our $NATGAS long at 64.25.",
                 "recap", MessageClass.RETROSPECTIVE, id="dollar sign, recap"),
    pytest.param(OPEN_BARE, "Natgas closed 2% higher.", "Closing our natgas long at 64.25.",
                 "announcement", MessageClass.EXIT_ANNOUNCEMENT, id="bare name control, market report"),
    pytest.param(OPEN_BARE, "Natgas closed at 61.75 yesterday.", "Closing our natgas long at 64.25.",
                 "recap", MessageClass.RETROSPECTIVE, id="bare name control, recap"),
])
def test_a_market_report_reads_as_an_exit_and_closes_the_idea_as_the_bare_name_does(
        opening, report, later_close, kind, message_class):
    # Known consequence (S5): a report of the market's own close is read as the publisher's exit of the
    # open natural gas idea and closes it in the book, so the real exit that follows finds no idea.
    it = TklInterpreter()
    it.ingest(post("p1", opening))
    got = it.ingest(post("p2", report, minutes=1))
    c = got.classifications[0]
    assert (c.message_class, c.exit_kind, c.asset, c.idea_reference) == (message_class, kind, "NATGAS", "p1:a1")
    assert it.context.open_ideas("NATGAS", T0 + timedelta(minutes=2)) == []
    (last, a), = trading(it.interpret(post("p3", later_close, minutes=2)))
    assert (last.message_class, last.ambiguities) == (MessageClass.CLOSE, ["NO_OPEN_IDEA_IN_CONTEXT"])
    assert held(a) == ["SOURCE_AMBIGUITIES", "NO_OPEN_IDEA_IN_CONTEXT"]


@pytest.mark.parametrize("mention", ["$NATGAS", "natgas"])
def test_a_ticker_exit_that_also_names_natural_gas_is_held(mention):
    # Known consequence (S4): main read the dollar-sign form as no market and closed the fund idea; now the
    # clause names a series and a ticker (MIXED_SERIES_AND_TICKER), as the bare name already does on main.
    _, got = after_opening(f"Closing our $UNG long at 0.3375, rotating into {mention}.",
                           opening="We are now long $UNG at 0.3125. Stop 0.2875.")
    (c, a), = trading(got)
    assert (c.message_class, c.asset, c.idea_reference, c.ambiguities) == \
        (MessageClass.CLOSE, "UNG", "p1:a1", ["MIXED_SERIES_AND_TICKER"])
    assert held(a) == ["SOURCE_AMBIGUITIES", "MIXED_SERIES_AND_TICKER"]


@pytest.mark.parametrize("mention", ["$NATGAS", "natgas"])
def test_an_ambiguous_opening_is_recorded_under_the_first_series_code(mention):
    # Known consequence (S4): two series in one clause hold the opening (MULTIPLE_SERIES_IN_CLAUSE), and
    # the book records the idea under the first code in SERIES order: natural gas, for a gold instruction.
    it = TklInterpreter()
    got = it.ingest(post("p1", f"We are now long gold at 18,250 while {mention} fades."))
    (c, a), = trading(got)
    assert (c.message_class, c.asset, c.ambiguities) == (MessageClass.OPEN, "NATGAS", ["MULTIPLE_SERIES_IN_CLAUSE"])
    assert held(a) == ["SOURCE_AMBIGUITIES", "MULTIPLE_SERIES_IN_CLAUSE"]
    assert book(it) == [("NATGAS", PositionSide.LONG, True)]


@pytest.mark.parametrize("text", [
    pytest.param("$NATGAS update. $UNG lagged. We are now long at 61.25. Stop 58.75.", id="fund in a later sentence"),
    pytest.param("$NATGAS / $UNG\nWe are now long at 61.25. Stop 58.75.", id="fund beside the series in a header"),
])
def test_a_fund_named_before_a_market_less_instruction_becomes_its_market(text):
    # Pre-existing carry rule (N2), the same on main: the last market named is carried, without the
    # ambiguity of the clause that named it, so the opening takes the fund.
    c, a = only_action(text)
    assert (c.message_class, c.asset, c.ambiguities) == (MessageClass.OPEN, "UNG", [])
    assert (a.instrument.symbol, a.instrument.asset_class) == ("UNG", AssetClass.ETF)


@pytest.mark.parametrize("opening, question, flagged", [
    pytest.param(OPEN_NATGAS, "$NATGAS: are we adding to the long here?", False, id="dollar sign"),
    pytest.param(OPEN_BARE, "Natgas: are we adding to the long here?", False, id="bare name"),
    pytest.param("We are now long $TLT at 512.50. Stop 497.50.", "$TLT: are we adding to the long here?", True,
                 id="ticker control"),
])
def test_with_the_hold_switch_on_a_natural_gas_question_is_not_detected(opening, question, flagged):
    # Known limit (N5): the hold candidate's question form accepts a ticker of one to five capitals before
    # the colon, so a natural gas question reads as an addition, held only by the missing instrument.
    _, got = after_opening(question, opening=opening, hold=True)
    (c, _), = trading(got)
    assert c.message_class == MessageClass.ADD
    assert (POSSIBLY_NOT_OWN_ACTION in c.ambiguities) is flagged


# ----------------------------------------------------------------------------- wrong readings kept from main

# Pre-existing wrong-market readings (N1), kept unchanged from main and NOT intended behaviour: TICKER_RE
# takes the short prefix as a ticker and the series names refuse a dollar sign before them, so these name
# an equity with no ambiguity on main and here. Correcting them changes posts without "$NATGAS"; it is a
# separate change.
KNOWN_WRONG = [("$NAT GAS", "NAT"), ("$NAT-GAS", "NAT"), ("$DOW JONES", "DOW"), ("$S&P 500", "S")]


@pytest.mark.parametrize("token, ticker", KNOWN_WRONG, ids=[t[0] for t in KNOWN_WRONG])
def test_known_wrong_market_readings_kept_from_main(token, ticker):
    c, a = only_action(f"We are now long {token} at 0.0425. Stop 0.0375.")
    assert (c.asset, c.ambiguities) == (ticker, [])
    assert (a.instrument.symbol, a.instrument.asset_class) == (ticker, AssetClass.EQUITY)


@pytest.mark.parametrize("text, market", [
    pytest.param("We are now long $SILVER and gold at 18,250. Stop 17,750.", "GOLD", id="silver unread beside gold"),
    pytest.param("We are now long natgas and $SILVER at 18,250. Stop 17,750.", "NATGAS",
                 id="silver unread beside the bare natural gas name"),
])
def test_a_dollar_sign_series_left_unread_is_invisible_beside_a_bare_market_name(text, market):
    # Known wrong reading kept from main: "$SILVER" names no market, so a clause whose other market is a
    # bare name seems to name one market only and gets no ambiguity. (Beside "$NATGAS" it is held: see
    # test_natural_gas_by_dollar_sign_beside_another_unread_dollar_sign_word_is_held.)
    c, _ = only_action(text)
    assert (c.asset, c.ambiguities) == (market, [])


@pytest.mark.parametrize("later, stop", [
    pytest.param("$TLT is fine. Raising the stop on $RUSSELL 2000 to 505.", "2000", id="index number becomes the stop"),
    pytest.param("$TLT is fine. $SILVER: raising the stop to 9,125.50.", "9125.50", id="silver stop goes to the ticker"),
])
def test_a_market_less_stop_change_naming_an_unread_market_takes_the_carried_ticker(later, stop):
    # Known limit kept from main (the six other names are not read): the clause names no market the
    # interpreter reads, so it takes the market carried from the earlier clause and the stop goes to that
    # idea. "$RUSSELL 2000" is never attached to an RTY idea, but its number becomes the ticker's stop.
    _, got = after_opening(later, opening="We are now long $TLT at 512.50. Stop 497.50.")
    (c, a), = trading(got)
    assert (c.message_class, c.asset, c.idea_reference, c.ambiguities) == (MessageClass.MODIFY, "TLT", "p1:a1", [])
    assert a.stop_price == stop
