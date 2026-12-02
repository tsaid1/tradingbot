"""What-if only (owner, 1 December 2026, DECIDED 66; simulation only): an index reference read by its
timestamped LAST price, and the family stop rule measured from the live reference value.

Four keys, each accepted ONLY in a mapping file marked ``what_if`` (no service can load one):
``[entry_anchor] reference_price = "LAST"`` with ``max_reference_last_age_seconds``, the
family-level ``max_stop_distance_from``, and (DECIDED 69) the family-level ``explicit_entries =
"HOLD"``. Every parsing rule and every decision path, with the
fixture of the approved setup (fixtures/what_if/sp500_approved_setup.toml), invented levels and
simulated quotes only. The levels of the two stop-distance cases are the follow harness's own
invented input (a stop 2.58 % from the live index and 3.07 % from the stated level, and the
reverse). No broker, no network.
"""

from __future__ import annotations

import re
import tomllib
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from tradingbot.event_models import ParsedPost, PriceBasis, Timing, TradeAction
from tradingbot.execution.broker import ContractRef
from tradingbot.models import (
    Action,
    AssetClass,
    Instrument,
    LegQuote,
    MappedQuote,
    MarketTerms,
    MockPolicy,
    Position,
    PositionSide,
)
from tradingbot.runtime.mapping import (
    WHAT_IF_KEY_MODES,
    FamilyMapping,
    MappingPolicy,
    WhatIfMappingRefused,
)
from tradingbot.validator import gate_action

REPO = Path(__file__).resolve().parents[1]
FIXTURE = REPO / "fixtures" / "what_if" / "sp500_approved_setup.toml"
SHIPPED = REPO / "config" / "instrument_mapping.toml"
NOW = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)  # a Wednesday, 10:00 in New York
SPY = Instrument(asset_class=AssetClass.ETF, symbol="SPY")
SPY_C = ContractRef(symbol="SPY", asset_class=AssetClass.ETF, sec_type="STK", exchange="SMART",
                    con_id=1001)
SPX_C = ContractRef(symbol="SPX", asset_class=AssetClass.INDEX, sec_type="IND", exchange="CBOE",
                    con_id=1002)
# The service-wide policy of the follow harness and the demonstration: the product's mock values
# with a 5 s quote age.
POLICY = MockPolicy(quantity=2, quantity_per_add=2, max_notional_usd=Decimal(100000),
                    max_signal_age_seconds=90, max_quote_age_seconds=5)
WHAT_IF_LINE = re.compile(r"^what_if = .*\n", re.MULTILINE)


# ------------------------------------------------------------------ helpers


def fixture_text(*, drop: tuple[str, ...] = (), set_: dict[str, str] | None = None,
                 what_if: bool = True) -> str:
    """The fixture's text with whole key lines dropped or replaced (``set_``: key -> new line)."""
    out = []
    for line in FIXTURE.read_text(encoding="utf-8").splitlines(keepends=True):
        key = line.split(" = ", 1)[0].strip()
        if key in drop:
            continue
        if set_ and key in set_:
            line = set_[key] + "\n"
        out.append(line)
    text = "".join(out)
    return text if what_if else WHAT_IF_LINE.sub("", text)


def write(tmp_path: Path, text: str, name: str = "m.toml") -> Path:
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def entry(text: str | None = None) -> FamilyMapping:
    return FamilyMapping.model_validate(tomllib.loads(text or fixture_text())["mapping"][0])


def terms(e: FamilyMapping | None = None, **kw) -> MarketTerms:
    return (e or entry()).terms(SPY, SPY_C, SPX_C).model_copy(update=kw)


def spx(last="5000", *, age=1.0, quality="LIVE", bid=None, ask=None, at=NOW,
        updated: datetime | None | str = "auto") -> LegQuote:
    """The index as the read-only adapter delivers it: a last price with its own update time
    (``age`` seconds old), no bid or ask unless given."""
    seen = at - timedelta(seconds=age)
    return LegQuote(contract_key=SPX_C.contract_key, bid=Decimal(bid) if bid else None,
                    ask=Decimal(ask) if ask else None,
                    last=Decimal(last) if last is not None else None, observed_at=seen,
                    quality=quality, updated_at=seen if updated == "auto" else updated,
                    bid_at=seen if bid else None, ask_at=seen if ask else None)


def mq(t: MarketTerms, *, bid="499.99", ask="500.01", bid_age=1.0, ask_age=1.0,
       ref: LegQuote | None | str = "auto", anchor="5000", at=NOW) -> MappedQuote:
    return MappedQuote(symbol="SPY", bid=Decimal(bid), ask=Decimal(ask),
                       observed_at=at - timedelta(seconds=max(bid_age, ask_age)), quality="LIVE",
                       terms=t, reference=spx(at=at) if ref == "auto" else ref,
                       bid_at=at - timedelta(seconds=bid_age), ask_at=at - timedelta(seconds=ask_age),
                       entry_anchors={"a1": Decimal(anchor)} if anchor else {})


def act(*, stop="4875", target="5150", side=PositionSide.LONG, action=Action.OPEN, entry=None,
        idea=None) -> TradeAction:
    return TradeAction(
        action_id="a1", action=action, timing=Timing.CURRENT, instrument=SPY, position_side=side,
        idea_reference=idea, price_basis=PriceBasis.SOURCE_SERIES, source_market_symbol="SPX",
        entry_reference=entry, stop_price=stop if action == Action.OPEN else None,
        target_price=target if action == Action.OPEN else None, explicit_instruction=True,
        evidence=["invented"])


def gate(a, q, *, now=NOW, age=5.0, policy=POLICY, pos=None):
    """``age``: the signal's age at the decision (seconds since publication)."""
    return gate_action(a, now - timedelta(seconds=age), q, policy, pos, now=now)


LIVE_KEY = 'max_stop_distance_from = "LIVE_REFERENCE"'
STATED_KEY = 'max_stop_distance_from = "STATED_LEVEL"'
LAST_KEYS = ("reference_price", "max_reference_last_age_seconds")
FAMILY_KEYS = ("max_stop_distance_from", "explicit_entries")
ALL_KEYS = FAMILY_KEYS + LAST_KEYS


# ================================================================== the loader: what-if only


def test_the_fixture_is_a_what_if_file_that_no_service_can_load():
    with pytest.raises(WhatIfMappingRefused):
        MappingPolicy.from_toml(FIXTURE)
    p = MappingPolicy.from_toml(FIXTURE, allow_what_if=True)
    assert p.what_if and p.executable_assets == ["SPX"]
    e = p.entries["SPX"]
    assert e.what_if_only_keys() == ["max_stop_distance_from", "explicit_entries",
                                     "entry_anchor.reference_price",
                                     "entry_anchor.max_reference_last_age_seconds"]
    assert e.explicit_entries == "HOLD"
    r = e.entry_anchor
    assert (r.reference_price, r.max_reference_last_age_seconds, r.max_quote_age_seconds,
            r.max_adverse_move, r.max_favourable_move, r.max_signal_age_seconds, r.anchor_scope,
            r.environment) == ("LAST", 5, 3, "0.3%", "0.6%", 90, "SINGLE_MARKET_POST", "PAPER")
    assert (e.basis, e.reference.sec_type, e.reference.symbol, e.reference.exchange,
            e.execution.symbol, e.execution.asset_class) == (
        "REFERENCE_TRIGGER", "IND", "SPX", "CBOE", "SPY", "ETF")
    assert (e.sizing.units_per_signal, e.sizing.max_units, e.sizing.max_notional) == (
        2, 2, Decimal(2000))
    assert e.long_only and e.max_stop_distance == "3%"
    assert e.max_stop_distance_from == "LIVE_REFERENCE"
    assert e.session.regular == ["09:30-16:00"] and e.session.timezone == "America/New_York"
    assert not e.reference_trigger.require_backstop


@pytest.mark.parametrize("keep", [
    ("max_stop_distance_from",),
    ("explicit_entries",),
    LAST_KEYS,
    ALL_KEYS,
])
def test_each_key_is_refused_outside_a_what_if_file(tmp_path, keep):
    """The same entry, unmarked: refused as soon as it states any of the four keys."""
    drop = tuple(k for k in ALL_KEYS if k not in keep)
    path = write(tmp_path, fixture_text(drop=drop, what_if=False))
    with pytest.raises(WhatIfMappingRefused, match="accepted only in a what-if mapping file"):
        MappingPolicy.from_toml(path)
    with pytest.raises(WhatIfMappingRefused):
        MappingPolicy.from_toml(path, allow_what_if=True)  # the file is not marked what_if


def test_the_stated_level_value_is_refused_outside_a_what_if_file_too(tmp_path):
    path = write(tmp_path, fixture_text(drop=LAST_KEYS + ("explicit_entries",),
                                        set_={"max_stop_distance_from": STATED_KEY},
                                        what_if=False))
    with pytest.raises(WhatIfMappingRefused, match="max_stop_distance_from"):
        MappingPolicy.from_toml(path)


def test_without_the_keys_the_unmarked_entry_loads_as_today(tmp_path):
    path = write(tmp_path, fixture_text(drop=ALL_KEYS, what_if=False))
    e = MappingPolicy.from_toml(path).entries["SPX"]
    assert e.what_if_only_keys() == []
    assert (e.max_stop_distance_from, e.explicit_entries, e.entry_anchor.reference_price,
            e.entry_anchor.max_reference_last_age_seconds) == (None, None, None, None)


def test_a_policy_built_in_code_refuses_the_keys_without_a_what_if_marker():
    e = entry()
    with pytest.raises(WhatIfMappingRefused, match="SPX"):
        MappingPolicy([e])
    assert MappingPolicy([e], what_if="invented analysis").entries["SPX"] is e


def test_the_keys_run_in_mock_mode_only():
    p = MappingPolicy.from_toml(FIXTURE, allow_what_if=True)
    assert WHAT_IF_KEY_MODES == ("mock",)
    p.check_mode("mock")
    for mode in ("shadow", "paper", "live"):
        with pytest.raises(ValueError, match="what-if"):
            p.check_mode(mode)
    # Without the keys the existing allow-list is unchanged (the anchored rule: mock and shadow).
    plain = MappingPolicy([entry(fixture_text(drop=ALL_KEYS))],
                          what_if="invented analysis")
    plain.check_mode("shadow")


def test_the_shipped_mapping_states_none_of_the_keys():
    p = MappingPolicy.from_toml(SHIPPED)
    for e in p.entries.values():
        assert e.what_if_only_keys() == []
        dumped = e.model_dump_json(exclude=e.unset_risk_fields())
        for key in ALL_KEYS:
            assert key not in dumped
    text = SHIPPED.read_text(encoding="utf-8")
    body = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    for key in ALL_KEYS:
        assert key not in body  # documented in comments at most, never set


# ================================================================== the loader: each key's rules


@pytest.mark.parametrize("change,message", [
    ({"drop": ("max_reference_last_age_seconds",)}, "stated together"),
    ({"drop": ("reference_price",)}, "stated together"),
    ({"set_": {"max_reference_last_age_seconds": "max_reference_last_age_seconds = 5.1"}},
     "above its ceiling of 5 s"),
    ({"set_": {"max_reference_last_age_seconds": "max_reference_last_age_seconds = 0"}},
     "greater than 0"),
    ({"set_": {"max_reference_last_age_seconds": 'max_reference_last_age_seconds = "5"'}},
     "valid"),
    ({"set_": {"max_reference_last_age_seconds": "max_reference_last_age_seconds = true"}},
     "valid"),
    ({"set_": {"max_reference_last_age_seconds": "max_reference_last_age_seconds = nan"}},
     "greater than 0|finite number"),
    ({"set_": {"max_reference_last_age_seconds": "max_reference_last_age_seconds = inf"}},
     "finite number|ceiling"),
    ({"set_": {"reference_price": 'reference_price = "BID_ASK"'}}, "Input should be 'LAST'"),
    ({"set_": {"max_stop_distance_from": 'max_stop_distance_from = "ANCHOR"'}},
     "Input should be 'STATED_LEVEL' or 'LIVE_REFERENCE'"),
    ({"set_": {"explicit_entries": 'explicit_entries = "SEND"'}}, "Input should be 'HOLD'"),
    ({"set_": {"explicit_entries": "explicit_entries = true"}}, "Input should be 'HOLD'"),
])
def test_the_loader_refuses_a_malformed_key(change, message):
    with pytest.raises(ValueError, match=message):
        entry(fixture_text(**change))


def test_the_stop_measure_is_a_family_key_never_inside_entry_anchor():
    text = fixture_text(drop=("max_stop_distance_from",)).replace(
        "environment = \"PAPER\"", "environment = \"PAPER\"\n" + LIVE_KEY)
    with pytest.raises(ValueError, match="Extra inputs are not permitted"):
        entry(text)


def _family(basis_lines: str, *, reference='{ sec_type = "IND", symbol = "SPX", '
            'exchange = "CBOE", currency = "USD" }', rule: str = "", extra: str = "") -> str:
    return f"""
[[mapping]]
family = "SPX"
{basis_lines}
reference = {reference}
execution = {{ sec_type = "STK", asset_class = "ETF", symbol = "SPY", exchange = "SMART", currency = "USD" }}
sizing = {{ units_per_signal = 2, max_units = 2, max_notional = "2000" }}
session = {{ policy = "REGULAR_ONLY", timezone = "America/New_York", days = ["MON"], regular = ["09:30-16:00"] }}
max_stop_distance = "3%"
{extra}
{rule}
"""


TRIGGER = ('basis = "REFERENCE_TRIGGER"\nreference_trigger = { released_order_type = "MKT", '
           'reference_hours = ["09:30-16:00"], require_backstop = false }')
ANCHOR = ('entry_rule = "REFERENCE_AS_COLLAR"\n[mapping.entry_anchor]\nmax_adverse_move = "0.3%"\n'
          'max_favourable_move = "0.6%"\nmax_signal_age_seconds = 90\n'
          'anchor_scope = "SINGLE_MARKET_POST"\nmax_quote_age_seconds = 3\n'
          'max_abs_basis = "100000"\nmax_basis_age_seconds = 5\nenvironment = "PAPER"\n')
LAST = 'reference_price = "LAST"\nmax_reference_last_age_seconds = 5\n'


def test_the_last_price_is_only_for_an_index_reference_on_a_reference_trigger():
    entry(_family(TRIGGER, rule=ANCHOR + LAST))  # loads
    spot = '{ sec_type = "CMDTY", symbol = "QSPOT", exchange = "SIMSPOT", currency = "USD" }'
    with pytest.raises(ValueError, match="whose reference is an index"):
        entry(_family(TRIGGER, reference=spot, rule=ANCHOR + LAST))
    future = """
[[mapping]]
family = "QIDX"
basis = "BASIS_SHIFT"
reference = { sec_type = "IND", symbol = "QIDX", exchange = "SIMIDX", currency = "USD" }
execution = { sec_type = "FUT", symbol = "QIF", exchange = "SIMFUT", currency = "USD", multiplier = "5", min_tick = "0.25" }
contract_selection = { rule = "EXPLICIT_OR_NEAREST", min_business_days_to_roll = 6 }
contracts = [ { month = "202612", roll_date = 2026-12-10 } ]
sizing = { units_per_signal = 1, max_units = 2, max_notional = "60000" }
session = { policy = "REGULAR_ONLY", timezone = "UTC", days = ["MON"], regular = ["13:00-21:00"] }
roll = { business_days_before = 3, action = "FLATTEN" }
basis_shift = { max_abs_basis = "40", max_age_seconds = 5, scale_ratio = "1" }
max_stop_distance = "3%"
entry_rule = "REFERENCE_AS_COLLAR"
[mapping.entry_anchor]
max_adverse_move = "0.3%"
max_favourable_move = "0.6%"
max_signal_age_seconds = 90
anchor_scope = "SINGLE_MARKET_POST"
max_quote_age_seconds = 3
environment = "PAPER"
"""
    entry(future)  # the same family without the key loads
    with pytest.raises(ValueError, match="only for a REFERENCE_TRIGGER family"):
        entry(future + LAST)


def test_the_last_price_needs_the_anchored_rule():
    without_rule = ANCHOR.replace('entry_rule = "REFERENCE_AS_COLLAR"\n', "") + LAST
    with pytest.raises(ValueError, match=re.escape("needs its [entry_anchor] limits")):
        entry(_family(TRIGGER, rule=without_rule))


@pytest.mark.parametrize("value", ["LIVE_REFERENCE", "STATED_LEVEL"])
def test_the_stop_measure_needs_the_family_stop_rule(value):
    text = _family(TRIGGER, extra=f'max_stop_distance_from = "{value}"').replace(
        'max_stop_distance = "3%"\n', "", 1)
    with pytest.raises(ValueError, match="needs max_stop_distance"):
        entry(text)


def test_the_live_reference_measure_is_only_for_an_anchored_reference_trigger():
    entry(_family(TRIGGER, extra=LIVE_KEY, rule=ANCHOR))  # loads
    with pytest.raises(ValueError, match="only for entry_rule = REFERENCE_AS_COLLAR"):
        entry(_family(TRIGGER, extra=LIVE_KEY))  # explicit entries only
    direct = _family('basis = "DIRECT"', extra=LIVE_KEY, rule=ANCHOR).replace(
        'reference = { sec_type = "IND", symbol = "SPX", exchange = "CBOE", currency = "USD" }',
        'reference = { sec_type = "STK", asset_class = "ETF", symbol = "SPY", exchange = "SMART", '
        'currency = "USD" }').replace('family = "SPX"', 'family = "SPY"').replace(
        'max_abs_basis = "100000"\nmax_basis_age_seconds = 5\n', "")
    entry(direct.replace(LIVE_KEY, ""))  # the same DIRECT family without the key loads
    with pytest.raises(ValueError, match="REFERENCE_TRIGGER family"):
        entry(direct)
    entry(_family(TRIGGER, extra=STATED_KEY))  # today's measure: any family with the stop rule


# ================================================================== the terms and the records


def test_the_terms_carry_the_keys_and_default_to_none():
    t = terms()
    assert (t.anchor_reference_price, t.anchor_max_reference_last_age_seconds,
            t.max_stop_distance_from) == ("LAST", 5, "LIVE_REFERENCE")
    assert (t.anchor_max_quote_age_seconds, t.anchor_max_signal_age_seconds) == (3, 90)
    plain = terms(entry(fixture_text(drop=ALL_KEYS)))
    assert (plain.anchor_reference_price, plain.anchor_max_reference_last_age_seconds,
            plain.max_stop_distance_from) == (None, None, None)
    for name in ("anchor_reference_price", "anchor_max_reference_last_age_seconds",
                 "max_stop_distance_from"):
        assert MarketTerms.model_fields[name].default is None  # additive: absent is today


def test_an_entry_without_the_keys_is_serialised_exactly_as_before():
    """The recorded copy of an idea's entry (``exec_positions.mapping_terms``) and every other
    dump: a key that is not stated is left out, so the bytes are those of the entry before the
    keys existed."""
    e = entry(fixture_text(drop=ALL_KEYS))
    keys = set(FAMILY_KEYS)
    anchor_keys = {"reference_price", "max_reference_last_age_seconds"}
    explicit = e.model_dump_json(exclude={"max_stop_distance_from": True,
                                          "explicit_entries": True,
                                          "entry_anchor": anchor_keys})
    assert e.model_dump_json() == explicit
    assert not keys & set(e.model_dump()) and not anchor_keys & set(e.model_dump()["entry_anchor"])
    full = entry()
    dumped = full.model_dump()
    assert dumped["max_stop_distance_from"] == "LIVE_REFERENCE"
    assert dumped["explicit_entries"] == "HOLD"
    assert dumped["entry_anchor"]["reference_price"] == "LAST"
    assert dumped["entry_anchor"]["max_reference_last_age_seconds"] == 5
    assert FamilyMapping.model_validate_json(full.model_dump_json()) == full


# ================================================================== the gateway: the last price


def test_the_opening_is_decided_on_a_last_only_index_quote():
    g = gate(act(), mq(terms()))
    assert g.status == "APPROVE", g.reasons
    assert g.reasons == ["PAPER_OPEN", "MAPPING_REFERENCE_TRIGGER", "REFERENCE_AS_COLLAR",
                         "ENTRY_ANCHOR_REFERENCE_LAST", "STOP_DISTANCE_FROM_LIVE_REFERENCE"]
    p = g.plan
    assert (p.entry_anchor, p.anchor_series, p.anchor_live) == (
        Decimal(5000), "REFERENCE", Decimal(5000))
    assert p.entry_limit == p.execution_reference == Decimal("500.01")  # SPY's own ask
    assert (p.anchor_max_quote_age_seconds, p.anchor_max_signal_age_seconds) == (3, 90)
    assert p.protection_series == "REFERENCE" and (p.stop, p.target) == (Decimal(4875),
                                                                          Decimal(5150))
    assert p.quantity == 2 and p.entry_reference is None


def test_without_the_key_the_last_only_index_holds_as_today():
    """The harness's first stop, unchanged when the key is absent."""
    t = terms(entry(fixture_text(drop=LAST_KEYS)))
    g = gate(act(), mq(t))
    assert g.status == "HOLD"
    assert g.reasons == ["ENTRY_ANCHOR_QUOTE_SIDE_MISSING", "LEG:REFERENCE"]


def test_the_stated_level_is_compared_with_the_last_never_a_bid_or_ask():
    """A two-sided index quote whose ask is beyond the bound and whose last is at the level: on
    the last the entry is inside the range; on today's rule (the ask) it is chasing."""
    ref = spx("5000", bid="4990", ask="5016")
    on = gate(act(), mq(terms(), ref=ref))
    assert on.status == "APPROVE" and on.plan.anchor_live == Decimal(5000), on.reasons
    off = gate(act(), mq(terms(entry(fixture_text(drop=LAST_KEYS))), ref=ref))
    assert off.reasons[0] == "ENTRY_ANCHOR_ADVERSE_MOVE"


@pytest.mark.parametrize("last,status,reason", [
    ("4970.00", "APPROVE", None),          # 0.994 x R, inclusive
    ("4969.99", "HOLD", "ENTRY_ANCHOR_FAVOURABLE_MOVE"),
    ("5015.00", "APPROVE", None),          # 1.003 x R, inclusive
    ("5015.01", "HOLD", "ENTRY_ANCHOR_ADVERSE_MOVE"),
])
def test_the_range_is_inclusive_on_the_last(last, status, reason):
    g = gate(act(), mq(terms(), ref=spx(last)))
    assert g.status == status, g.reasons
    if reason:
        assert g.reasons[0] == reason and g.plan is None
    else:
        assert g.plan.anchor_live == Decimal(last)


@pytest.mark.parametrize("age,status", [(0.0, "APPROVE"), (5.0, "APPROVE"), (5.1, "HOLD")])
def test_the_last_is_at_most_five_seconds_old_by_its_own_time(age, status):
    g = gate(act(), mq(terms(), ref=spx(age=age)))
    assert g.status == status, g.reasons
    if status == "HOLD":
        assert g.reasons == ["ENTRY_ANCHOR_REFERENCE_LAST_STALE", "MAX_AGE:5", "LEG:REFERENCE"]


def test_the_age_is_measured_from_the_last_s_own_time_not_its_receipt():
    received_now_updated_earlier = spx(age=0.0, updated=NOW - timedelta(seconds=5.1))
    g = gate(act(), mq(terms(), ref=received_now_updated_earlier))
    assert g.reasons == ["ENTRY_ANCHOR_REFERENCE_LAST_STALE", "MAX_AGE:5", "LEG:REFERENCE"]


@pytest.mark.parametrize("ref,reasons", [
    (spx(quality="DELAYED"), ["ENTRY_ANCHOR_REFERENCE_LAST_NOT_LIVE", "QUALITY:DELAYED"]),
    (spx(quality="FROZEN"), ["ENTRY_ANCHOR_REFERENCE_LAST_NOT_LIVE", "QUALITY:FROZEN"]),
    (spx(quality="UNAVAILABLE"), ["ENTRY_ANCHOR_REFERENCE_LAST_NOT_LIVE", "QUALITY:UNAVAILABLE"]),
    (None, ["ENTRY_ANCHOR_REFERENCE_LAST_NOT_LIVE", "QUALITY:UNAVAILABLE"]),
    (spx(last=None), ["ENTRY_ANCHOR_REFERENCE_LAST_MISSING"]),
    (spx(last="0"), ["ENTRY_ANCHOR_REFERENCE_LAST_MISSING"]),
    # A quote model refuses a nan price; one that bypassed validation still holds.
    (spx().model_copy(update={"last": Decimal("NaN")}), ["ENTRY_ANCHOR_REFERENCE_LAST_MISSING"]),
    (spx(updated=None), ["ENTRY_ANCHOR_REFERENCE_LAST_TIME_UNKNOWN"]),
    (spx(updated=datetime(2026, 12, 16, 15, 0)), ["ENTRY_ANCHOR_REFERENCE_LAST_TIME_UNKNOWN"]),
    (spx(updated=NOW + timedelta(seconds=0.6)), ["ENTRY_ANCHOR_REFERENCE_LAST_FUTURE"]),
])
def test_a_last_that_is_not_usable_holds_with_its_own_code(ref, reasons):
    g = gate(act(), mq(terms(), ref=ref))
    assert g.status == "HOLD" and g.plan is None
    assert g.reasons == [*reasons, "LEG:REFERENCE"]


def test_a_stamp_at_most_half_a_second_ahead_of_the_clock_is_accepted():
    g = gate(act(), mq(terms(), ref=spx(updated=NOW + timedelta(seconds=0.5))))
    assert g.status == "APPROVE", g.reasons


def test_the_policy_quote_age_still_bounds_the_index_after_the_family_s_own_check():
    """The service-wide quote age keeps applying to both legs: set it below 5 s and it refuses a
    4 s old last with its existing codes (the stricter wins)."""
    tight = POLICY.model_copy(update={"max_quote_age_seconds": 3})
    g = gate(act(), mq(terms(), ref=spx(age=4.0)), policy=tight)
    assert g.reasons == ["REFERENCE_QUOTE_NOT_FRESH", "REFERENCE_QUOTE_STALE"]
    assert gate(act(), mq(terms(), ref=spx(age=4.0))).status == "APPROVE"


def test_a_crossed_two_sided_index_quote_still_holds():
    g = gate(act(), mq(terms(), ref=spx(bid="5001", ask="4999")))
    assert g.reasons == ["REFERENCE_QUOTE_NOT_FRESH", "REFERENCE_QUOTE_CROSSED"]


# ================================================================== the gateway: two separate ages


@pytest.mark.parametrize("bid_age,ask_age,reasons", [
    (3.0, 3.0, None),
    (1.0, 3.1, ["ENTRY_ANCHOR_QUOTE_SIDE_STALE", "SIDE:ASK", "MAX_AGE:3", "LEG:EXECUTION"]),
    (3.1, 1.0, ["ENTRY_ANCHOR_QUOTE_SIDE_STALE", "SIDE:BID", "MAX_AGE:3", "LEG:EXECUTION"]),
])
def test_spy_sides_keep_their_own_three_second_limit(bid_age, ask_age, reasons):
    g = gate(act(), mq(terms(), bid_age=bid_age, ask_age=ask_age, ref=spx(age=4.5)))
    if reasons is None:
        assert g.status == "APPROVE", g.reasons
    else:
        assert g.status == "HOLD" and g.reasons == reasons


def test_the_two_ages_are_separate_settings():
    """A 4 s old last passes the index's 5 s; the same 4 s on a SPY side does not pass its 3 s;
    and a last-age of 2 s refuses the 4 s old last while SPY at 3 s still passes."""
    assert gate(act(), mq(terms(), ref=spx(age=4.0))).status == "APPROVE"
    assert gate(act(), mq(terms(), ask_age=4.0)).reasons[0] == "ENTRY_ANCHOR_QUOTE_SIDE_STALE"
    two = terms(anchor_max_reference_last_age_seconds=2)
    assert gate(act(), mq(two, ref=spx(age=4.0))).reasons[:2] == [
        "ENTRY_ANCHOR_REFERENCE_LAST_STALE", "MAX_AGE:2"]
    assert gate(act(), mq(two, ask_age=3.0, bid_age=3.0, ref=spx(age=2.0))).status == "APPROVE"


# ================================================================== the gateway: the stop distance

# The follow harness's invented input (its case H3): A, the live index at 0.995 x R and a
# stop 2.58 % below it, 3.07 % below R; B, the reverse: the live index at 1.002 x R, a stop 2.91 %
# below R and 3.10 % below the live index.
CASE_A = {"anchor": "1362.53", "last": "1355.72", "stop": "1320.71", "target": "1391.83"}
CASE_B = {"anchor": "1359.38", "last": "1362.10", "stop": "1319.83", "target": "1402.57"}
SPY_136 = {"bid": "136.18", "ask": "136.20"}


def _case(case, measure: str | None):
    set_ = {"max_stop_distance_from": measure} if measure else None
    drop = () if measure else ("max_stop_distance_from",)
    t = terms(entry(fixture_text(set_=set_, drop=drop)))
    q = mq(t, ref=spx(case["last"]), anchor=case["anchor"], **SPY_136)
    return gate(act(stop=case["stop"], target=case["target"]), q)


def test_the_distances_of_the_harness_input():
    for case, live, stated in ((CASE_A, "2.58", "3.07"), (CASE_B, "3.10", "2.91")):
        a, s, last = (Decimal(case[k]) for k in ("anchor", "stop", "last"))
        assert f"{(last - s) / last * 100:.2f}" == live
        assert f"{(a - s) / a * 100:.2f}" == stated


def test_a_stop_within_three_percent_of_the_live_index_is_accepted_when_measured_from_it():
    g = _case(CASE_A, LIVE_KEY)
    assert g.status == "APPROVE", g.reasons
    assert "STOP_DISTANCE_FROM_LIVE_REFERENCE" in g.reasons
    assert g.plan.anchor_live == Decimal("1355.72") and g.plan.entry_limit == Decimal("136.20")


@pytest.mark.parametrize("measure", [STATED_KEY, None])
def test_the_same_stop_is_refused_when_measured_from_the_stated_level(measure):
    g = _case(CASE_A, measure)
    assert g.status == "HOLD" and g.reasons == ["PROTECTIVE_STOP_TOO_FAR_FROM_ENTRY", "MAX:3%"]


def test_the_reverse_case_is_refused_under_both_measures():
    live = _case(CASE_B, LIVE_KEY)
    assert live.reasons == ["PROTECTIVE_STOP_TOO_FAR_FROM_LIMIT", "MAX:3%",
                            "FROM:LIVE_REFERENCE"]
    for measure in (STATED_KEY, None):
        g = _case(CASE_B, measure)
        assert g.reasons == ["PROTECTIVE_STOP_TOO_FAR_FROM_LIMIT", "MAX:3%"]


@pytest.mark.parametrize("stop,status", [("4850", "APPROVE"), ("4849.99", "HOLD")])
def test_exactly_three_percent_from_the_live_index_is_accepted(stop, status):
    g = gate(act(stop=stop), mq(terms(), ref=spx("5000"), anchor="5005"))
    assert g.status == status, g.reasons


def test_an_explicit_entry_is_decided_the_same_whatever_the_measure():
    """An explicit price is the entry decision's own price: its stop is measured from it as
    today, with or without the key."""
    a = act(entry="5000", stop="4851")
    decisions = []
    for measure, drop in ((LIVE_KEY, ()), (STATED_KEY, ()), (None, ("max_stop_distance_from",))):
        t = terms(entry(fixture_text(set_={"max_stop_distance_from": measure} if measure else None,
                                     drop=drop + LAST_KEYS)))
        decisions.append(gate(a, mq(t, ref=spx("5000", bid="4999.5", ask="5000.5"), anchor=None)))
    assert decisions[0] == decisions[1] == decisions[2]
    assert decisions[0].status == "APPROVE" and decisions[0].reasons == [
        "PAPER_OPEN", "MAPPING_REFERENCE_TRIGGER"]


@pytest.mark.parametrize("keys", [(), LAST_KEYS])
def test_an_explicit_entry_keeps_its_own_stop_measure_and_carries_no_marker(keys):
    """With the fixture's keys (the last price, the live measure) an explicit entry is decided
    exactly as today: no marker, and a stop more than 3 % from its own price is refused."""
    t = terms(entry(fixture_text(drop=keys)))
    q = mq(t, ref=spx("5000", bid="4999.5", ask="5000.5"), anchor=None)
    ok = gate(act(entry="5000", stop="4851"), q)
    assert ok.status == "APPROVE" and ok.reasons == ["PAPER_OPEN", "MAPPING_REFERENCE_TRIGGER"]
    far = gate(act(entry="5000", stop="4849"), q)
    assert far.reasons == ["PROTECTIVE_STOP_TOO_FAR_FROM_ENTRY", "MAX:3%"]


def test_the_last_price_check_on_its_own():
    from tradingbot.execution.broker import QuoteQuality
    from tradingbot.validator import anchor_last_problem
    fresh = NOW - timedelta(seconds=1)
    assert anchor_last_problem(Decimal(5000), fresh, QuoteQuality.LIVE, NOW, 5) == []
    for limit in (0, -1, float("nan"), float("inf"), None, True):
        assert anchor_last_problem(Decimal(5000), fresh, "LIVE", NOW, limit) == [
            "ENTRY_ANCHOR_RULE_INCOMPLETE"]
    assert anchor_last_problem(Decimal(5000), fresh, QuoteQuality.DELAYED, NOW, 5) == [
        "ENTRY_ANCHOR_REFERENCE_LAST_NOT_LIVE", "QUALITY:DELAYED"]
    assert anchor_last_problem(Decimal(-1), fresh, "LIVE", NOW, 5) == [
        "ENTRY_ANCHOR_REFERENCE_LAST_MISSING"]
    assert anchor_last_problem(Decimal(5000), NOW - timedelta(seconds=2.5), "LIVE", NOW, 2.5) == []
    assert anchor_last_problem(Decimal(5000), NOW - timedelta(seconds=2.6), "LIVE", NOW, 2.5) == [
        "ENTRY_ANCHOR_REFERENCE_LAST_STALE", "MAX_AGE:2.5"]


# ================================================================== the gateway: the rest unchanged


@pytest.mark.parametrize("age,policy_age,status,reasons", [
    (90.0, 90, "APPROVE", None),
    (90.1, 90, "BLOCK", ["SOURCE_STALE_OR_FUTURE"]),  # the policy's own 90 s acts first
    (90.1, 120, "HOLD", ["ENTRY_ANCHOR_SIGNAL_TOO_OLD", "MAX_AGE:90"]),  # the family's 90 s
])
def test_the_signal_age_from_publication_is_unchanged(age, policy_age, status, reasons):
    policy = POLICY.model_copy(update={"max_signal_age_seconds": policy_age})
    g = gate(act(), mq(terms()), age=age, policy=policy)
    assert g.status == status, g.reasons
    if reasons:
        assert g.reasons == reasons


@pytest.mark.parametrize("ny,status", [
    ("09:29:59", "HOLD"), ("09:30:00", "APPROVE"), ("15:59:59", "APPROVE"), ("16:00:00", "HOLD"),
])
def test_regular_hours_only(ny, status):
    h, m, s = (int(x) for x in ny.split(":"))
    now = datetime(2026, 12, 16, h + 5, m, s, tzinfo=UTC)  # New York is UTC-5 in December
    g = gate(act(), mq(terms(), at=now), now=now)
    assert g.status == status, g.reasons
    if status == "HOLD":
        assert g.reasons == ["OUTSIDE_PERMITTED_SESSION"]


def test_the_stop_is_still_required_and_on_the_protective_side():
    assert gate(act(stop=None), mq(terms())).reasons == ["PROTECTIVE_STOP_MISSING"]
    assert gate(act(stop="5010"), mq(terms())).reasons == ["STOP_DIRECTION_CONTRADICTION"]
    crossed = gate(act(stop="4990", target="5150"), mq(terms(), ref=spx("4985"), anchor="5000"))
    assert crossed.reasons == ["STOP_ALREADY_CROSSED_AT_ENTRY"]


def test_without_a_stated_level_it_holds_as_today():
    g = gate(act(), mq(terms(), anchor=None))
    assert g.reasons == ["OPEN_ENTRY_PRICE_MISSING", "ENTRY_ANCHOR_NOT_STATED"]


def test_two_shares_within_two_thousand_dollars_or_nothing():
    g = gate(act(), mq(terms(), bid="1000.49", ask="1000.51"))
    assert g.status == "BLOCK" and g.reasons == ["NOTIONAL_LIMIT"]


def test_a_short_is_held_at_the_mapping_stage():
    p = MappingPolicy.from_toml(FIXTURE, allow_what_if=True)
    a = act(side=PositionSide.SHORT, stop="5150", target="4875")
    d, inst = p.resolve(a, clause="We are now short $SPX, 5000 now.", now=NOW,
                        levels=[("REFERENCE", "5000"), ("STOP", "5150"), ("TARGET", "4875")])
    assert d.status == "UNRESOLVED" and d.reason == "MAPPING_LONG_ONLY" and inst is None


def test_the_mapping_stage_accepts_the_stated_level_as_the_anchor():
    p = MappingPolicy.from_toml(FIXTURE, allow_what_if=True)
    text = "We are now long $SPX, 5000 now. Stop 4875. Target 5150."
    a = act()
    d, inst = p.resolve(a, clause=text, now=NOW, post_text=text, post_actions=[a],
                        levels=[("REFERENCE", "5000"), ("STOP", "4875"), ("TARGET", "5150")])
    assert d.status == "SUPPORTED" and d.entry_anchor == "5000" and inst == SPY, d.reason


# ================================================================== forged terms (the gateway's own guard)


@pytest.mark.parametrize("update,reasons", [
    ({"anchor_max_reference_last_age_seconds": None},
     ["ENTRY_ANCHOR_RULE_INCOMPLETE", "REFERENCE_PRICE"]),
    ({"anchor_max_reference_last_age_seconds": float("nan")},
     ["ENTRY_ANCHOR_RULE_INCOMPLETE", "REFERENCE_PRICE"]),
    ({"basis": "BASIS_SHIFT", "max_abs_basis": Decimal(100000), "max_basis_age_seconds": 5,
      "anchor_max_abs_basis": None, "anchor_max_basis_age_seconds": None},
     ["ENTRY_ANCHOR_RULE_INCOMPLETE", "REFERENCE_PRICE"]),
    ({"anchor_max_reference_last_age_seconds": 6},
     ["ENTRY_ANCHOR_LIMIT_ABOVE_CEILING", "REFERENCE_LAST_AGE:6"]),
])
def test_terms_the_loader_would_refuse_hold_at_the_gateway(update, reasons):
    g = gate(act(), mq(terms(**update)))
    assert g.status == "HOLD" and g.reasons == reasons


def test_a_live_reference_measure_on_another_treatment_holds_at_the_gateway():
    t = terms(entry(fixture_text(drop=LAST_KEYS)), basis="BASIS_SHIFT",
              max_abs_basis=Decimal(100000), max_basis_age_seconds=5, anchor_max_abs_basis=None,
              anchor_max_basis_age_seconds=None)
    g = gate(act(), mq(t, ref=spx(bid="4999.5", ask="5000.5")))
    assert g.reasons == ["ENTRY_ANCHOR_RULE_INCOMPLETE", "MAX_STOP_DISTANCE_FROM"]


# ================================================================== an anchored add


def _add_terms(**kw):
    return terms(max_units=4, max_notional=Decimal(4000), **kw)


def test_an_anchored_add_is_decided_on_the_last_too():
    pos = Position(idea_id="9:a1", symbol="SPY", asset_class=AssetClass.ETF,
                   side=PositionSide.LONG, quantity=2, stop_price="4875")
    a = act(action=Action.ADD, idea="9:a1")
    g = gate(a, mq(_add_terms()), pos=pos)
    assert g.status == "APPROVE", g.reasons
    assert g.reasons == ["PAPER_ADD", "MAPPING_REFERENCE_TRIGGER", "REFERENCE_AS_COLLAR",
                         "ENTRY_ANCHOR_REFERENCE_LAST"]
    assert g.plan.anchor_live == Decimal(5000) and g.plan.entry_limit == Decimal("500.01")
    # An add reads the reference under the follow-up's own (unchanged) freshness check first, at
    # the policy's quote age; past it, the family's own 5 s on the last.
    stale = gate(a, mq(_add_terms(), ref=spx(age=5.1)), pos=pos)
    assert stale.reasons == ["REFERENCE_QUOTE_NOT_FRESH", "REFERENCE_QUOTE_STALE"]
    wide = POLICY.model_copy(update={"max_quote_age_seconds": 10})
    stale = gate(a, mq(_add_terms(), ref=spx(age=5.1)), pos=pos, policy=wide)
    assert stale.reasons == ["ENTRY_ANCHOR_REFERENCE_LAST_STALE", "MAX_AGE:5", "LEG:REFERENCE"]
    # The add's stop is already measured from the live value (today, every reference trigger):
    # the measure changes nothing for an add.
    far = pos.model_copy(update={"stop_price": "4849"})
    on = gate(a, mq(_add_terms()), pos=far)
    off = gate(a, mq(_add_terms(max_stop_distance_from=None)), pos=far)
    assert on == off and on.reasons == ["PROTECTIVE_STOP_TOO_FAR_FROM_LIMIT", "MAX:3%"]


# ================================================================== correction round 1


def test_without_the_hold_an_explicit_entry_is_sent_without_the_approved_terms():
    """What the product does WITHOUT explicit_entries = "HOLD" under the same terms (review B1;
    kept so that the difference the key makes stays visible). The hold acts at the mapping stage;
    when it does not, the gateway decides a stated entry price by the explicit path of a
    reference trigger: the index (its ask, else its last) within the policy's collar of the
    stated price, the stop from the stated price, then a SPY limit at the ask, once. None of the
    approved terms applies, and no marker says so."""
    t = terms()
    # A limit below the market (4980, the index at 5000) is approved to buy at SPY's ask now.
    below = gate(act(entry="4980"), mq(t, anchor=None))
    assert below.status == "APPROVE" and below.reasons == ["PAPER_OPEN",
                                                           "MAPPING_REFERENCE_TRIGGER"]
    p = below.plan
    assert (p.entry_rule, p.entry_reference, p.execution_reference) == (
        "EXPLICIT_ENTRY_ONLY", Decimal(4980), Decimal("500.01"))
    assert (p.entry_anchor, p.anchor_live, p.entry_limit, p.anchor_series) == (None,) * 4
    # No 0.994-1.003 range: the index 0.8 % above the stated price is inside the 1 % collar;
    # beyond the collar the refusal is the collar's.
    assert gate(act(entry="5000"), mq(t, ref=spx("5040"), anchor=None)).status == "APPROVE"
    assert gate(act(entry="5000"), mq(t, ref=spx("5050.01"), anchor=None)).reasons == [
        "ENTRY_PRICE_COLLAR"]
    # No 3 s per-side check on SPY: only the policy's 5 s quote age on its receipt.
    assert gate(act(entry="5000"), mq(t, ask_age=4.0, anchor=None)).status == "APPROVE"
    # No age of the index's own: a 2 s last limit does not apply; the policy's 5 s does.
    two = terms(anchor_max_reference_last_age_seconds=2)
    assert gate(act(entry="5000"), mq(two, ref=spx(age=4.0), anchor=None)).status == "APPROVE"
    assert gate(act(entry="5000"), mq(t, ref=spx(age=5.1), anchor=None)).reasons == [
        "REFERENCE_QUOTE_NOT_FRESH", "REFERENCE_QUOTE_STALE"]


def test_terms_without_the_keys_are_serialised_exactly_as_before():
    """Review B2: MarketTerms leaves an unset what-if term out of every dump, like the entry."""
    from tradingbot.models import WHAT_IF_TERMS
    plain = terms(entry(fixture_text(drop=ALL_KEYS)))
    assert plain.model_dump_json() == plain.model_dump_json(exclude=set(WHAT_IF_TERMS))
    assert not set(WHAT_IF_TERMS) & set(plain.model_dump())
    full = terms()
    dumped = full.model_dump()
    assert {k: dumped[k] for k in WHAT_IF_TERMS} == {
        "anchor_reference_price": "LAST", "anchor_max_reference_last_age_seconds": 5.0,
        "max_stop_distance_from": "LIVE_REFERENCE"}
    assert MarketTerms.model_validate_json(full.model_dump_json()) == full
    assert MarketTerms.model_validate_json(plain.model_dump_json()) == plain
    for key in WHAT_IF_TERMS:  # each is dropped on its own when unset
        one = full.model_copy(update={key: None})
        assert key not in one.model_dump() and len(one.model_dump()) == len(dumped) - 1


def _shadow_raw(tmp_path):
    from tradingbot.runtime.mock_multi_asset import EXECUTION, POLICY, SERVICE
    (tmp_path / "posts.jsonl").write_text("", encoding="utf-8")
    return {"mode": "shadow",
            "paths": {"state_dir": str(tmp_path / "state"), "halt_file": str(tmp_path / "HALT"),
                      "mapping_file": str(FIXTURE)},
            "source": {"kind": "replay", "file": str(tmp_path / "posts.jsonl"),
                       "compression": 1.0},
            "service": dict(SERVICE), "policy": {**POLICY, "max_quote_age_seconds": 5},
            "execution": {**EXECUTION, "expected_account": "SIM-SHADOW-0001"},
            "shadow": {"paper_config": "private/paper.toml"}}


def test_a_service_in_shadow_mode_refuses_the_fixture(tmp_path):
    """Review L2: the mode lock at the service, with every other lock passed (a what-if mapping
    allowed, a replay-file source, a real ShadowBroker over a session that refuses any use)."""
    from tradingbot.execution.shadow_broker import ShadowBroker
    from tradingbot.execution.sim_broker import SimBroker
    from tradingbot.runtime.config import parse_config
    from tradingbot.runtime.service import RuntimeService
    from tradingbot.runtime.sources import ReplayFileSource
    from tradingbot.runtime.store import RuntimeStore

    used: list[str] = []

    class Session:
        masked_account = "DU***1"

        def __getattr__(self, name):
            used.append(name)
            raise AssertionError(f"read-only session used: {name}")

    config = parse_config(_shadow_raw(tmp_path), base=tmp_path)
    assert config.mode == "shadow"
    store = RuntimeStore(config.runtime_db)  # per-transaction connections: nothing to close
    sim = SimBroker(tmp_path / "sim.sqlite3", strict=True)
    broker = ShadowBroker(sim, Session(), connect_session=Session)
    source = ReplayFileSource(config.source.file, store, compression=1.0)
    with pytest.raises(ValueError, match="what-if-only key .* runs in runtime mode "
                                         r"\('mock',\) only, not 'shadow'"):
        RuntimeService(config, source=source, broker=broker, store=store,
                       allow_what_if_mapping=True)
    assert used == []


@pytest.mark.parametrize("mode", ["paper", "live", "ibkr", "shadow-paper"])
def test_any_other_mode_is_refused_before_the_mapping_is_read(tmp_path, mode):
    from tradingbot.execution.sim_broker import SimBroker
    from tradingbot.runtime.config import ConfigError, parse_config
    from tradingbot.runtime.service import RuntimeService
    from tradingbot.runtime.sources import ReplayFileSource
    from tradingbot.runtime.store import RuntimeStore

    raw = {**_shadow_raw(tmp_path), "mode": mode}
    raw.pop("shadow")
    with pytest.raises(ConfigError):
        parse_config(raw, base=tmp_path)
    mock = parse_config({**raw, "mode": "mock",
                         "execution": {**raw["execution"], "expected_account": "SIM-PAPER-0001"}},
                        base=tmp_path)
    forged = mock.model_copy(update={"mode": mode})  # a config no loader would produce
    store = RuntimeStore(forged.runtime_db)
    # DECIDED 72 (R2P): mode "paper" exists for one experiment's binding; a forged paper config on
    # the simulator with a what-if allowance is refused before the mapping is read as well.
    match = ("never runs in paper mode" if mode == "paper"
             else "only mock mode or shadow mode may run")
    with pytest.raises(ValueError, match=match):
        RuntimeService(forged, source=ReplayFileSource(forged.source.file, store),
                       broker=SimBroker(tmp_path / "sim.sqlite3"), store=store,
                       allow_what_if_mapping=True)


# ================================================================== correction round 2: the hold
# Owner, 1 December 2026 (DECIDED 69): "Hold explicit-price entries in the approved fixture. If an
# open or add specifies an entry price, preserve the publisher's instruction and record it
# separately. It must not become an immediate SPY buy at the ask. A stated SPX reference level for
# an otherwise eligible 'open now' instruction still follows the approved anchor rule."


def _policy(hold: bool = True) -> MappingPolicy:
    text = fixture_text() if hold else fixture_text(drop=("explicit_entries",))
    return MappingPolicy([entry(text)], what_if="invented analysis")


def _resolve(p, a, text, levels, **kw):
    return p.resolve(a, clause=text, now=NOW, post_text=text, post_actions=[a], levels=levels,
                     **kw)


OPEN_AT_PRICE = "We are now long $SPX at {}. Stop 4875. Target 5150."


@pytest.mark.parametrize("price", ["4980", "5000", "5020"])  # below, at and above the market
def test_an_explicit_open_is_held_wherever_its_price_lies(price):
    a = act(entry=price)
    levels = [("ENTRY", price), ("STOP", "4875"), ("TARGET", "5150")]
    d, inst = _resolve(_policy(), a, OPEN_AT_PRICE.format(price), levels)
    assert (d.status, d.reason, d.family, d.entry_anchor) == (
        "UNRESOLVED", "MAPPING_EXPLICIT_ENTRY_HELD", "SPX", None)
    assert inst is None
    # The mark reaches the gateway, which holds: nothing approved, priced or sent.
    parsed = ParsedPost(actions=[a])
    mapped, _ = _policy().apply(parsed, clauses={"a1": OPEN_AT_PRICE.format(price)}, now=NOW,
                                post_text=OPEN_AT_PRICE.format(price), levels={"a1": levels})
    [held] = mapped.actions
    g = gate(held, mq(terms(), anchor=None))
    assert g.status == "HOLD" and g.plan is None
    assert g.reasons == ["SOURCE_AMBIGUITIES", "MAPPING_EXPLICIT_ENTRY_HELD"]


def test_without_the_key_the_same_open_is_supported_as_before():
    a = act(entry="4980")
    levels = [("ENTRY", "4980"), ("STOP", "4875"), ("TARGET", "5150")]
    d, inst = _resolve(_policy(hold=False), a, OPEN_AT_PRICE.format("4980"), levels)
    assert d.status == "SUPPORTED" and d.entry_anchor is None and inst == SPY, d.reason


@pytest.mark.parametrize("recorded", [False, True])
def test_an_explicit_add_is_held(recorded):
    a = act(action=Action.ADD, entry="5000", idea="9:a1")
    kw = {"recorded": {"9:a1": entry()}} if recorded else {}
    text = "Adding to our $SPX long at 5000."
    d, inst = _resolve(_policy(), a, text, [("ENTRY", "5000")], **kw)
    assert (d.status, d.reason) == ("UNRESOLVED", "MAPPING_EXPLICIT_ENTRY_HELD") and inst is None
    d2, _ = _resolve(_policy(hold=False), a, text, [("ENTRY", "5000")], **kw)
    assert d2.status == "SUPPORTED", d2.reason


def test_an_explicit_price_beside_a_reference_level_is_held():
    """The interpreter reads "long $SPX at 4980, 5000 now" as an explicit entry (ENTRY 4980) with
    a REFERENCE 5000 beside it: the explicit price is the action's entry, so it is held; the
    reference level is never used as an anchor for it."""
    a = act(entry="4980")
    text = "We are now long $SPX at 4980, 5000 now. Stop 4875. Target 5150."
    levels = [("ENTRY", "4980"), ("REFERENCE", "5000"), ("STOP", "4875"), ("TARGET", "5150")]
    d, inst = _resolve(_policy(), a, text, levels)
    assert (d.status, d.reason, d.entry_anchor) == (
        "UNRESOLVED", "MAPPING_EXPLICIT_ENTRY_HELD", None) and inst is None


def test_the_anchored_opening_is_not_held():
    """A stated reference level with no explicit price still follows the anchored rule."""
    text = "We are now long $SPX, 5000 now. Stop 4875. Target 5150."
    levels = [("REFERENCE", "5000"), ("STOP", "4875"), ("TARGET", "5150")]
    on, inst = _resolve(_policy(), act(), text, levels)
    off, _ = _resolve(_policy(hold=False), act(), text, levels)
    assert on == off and on.status == "SUPPORTED" and on.entry_anchor == "5000", on.reason
    assert inst == SPY


def _follow_up(kind: Action, **kw) -> TradeAction:
    return TradeAction(action_id="a1", action=kind, timing=Timing.CURRENT, instrument=SPY,
                       position_side=PositionSide.LONG, idea_reference="9:a1",
                       price_basis=PriceBasis.SOURCE_SERIES, source_market_symbol="SPX",
                       explicit_instruction=True, evidence=["invented"], **kw)


@pytest.mark.parametrize("a,text,levels", [
    (_follow_up(Action.MODIFY, stop_price="4925"), "Moving our $SPX stop to 4925.",
     [("STOP", "4925")]),
    (_follow_up(Action.REDUCE, close_fraction="0.5"), "Selling half of our $SPX long at 5020.",
     [("EXIT", "5020")]),
    (_follow_up(Action.CLOSE), "Closing our $SPX long.", []),
    # Even an exit that carries a price in the entry field is not held: OPEN and ADD only.
    (_follow_up(Action.REDUCE, close_fraction="0.5", entry_reference="5020"),
     "Selling half of our $SPX long at 5020.", [("EXIT", "5020")]),
    (_follow_up(Action.CLOSE, entry_reference="5010"), "Closing our $SPX long at 5010.",
     [("EXIT", "5010")]),
])
def test_exits_and_amendments_are_untouched_by_the_hold(a, text, levels):
    recorded = {"9:a1": entry()}
    on, inst_on = _resolve(_policy(), a, text, levels, recorded=recorded)
    off, inst_off = _resolve(_policy(hold=False), a, text, levels, recorded=recorded)
    assert on == off and inst_on == inst_off and on.status == "SUPPORTED", on.reason


def test_the_hold_key_alone_is_locked_like_the_others(tmp_path):
    text = fixture_text(drop=("max_stop_distance_from",) + LAST_KEYS)
    e = entry(text)
    assert e.what_if_only_keys() == ["explicit_entries"]
    with pytest.raises(WhatIfMappingRefused, match="explicit_entries"):
        MappingPolicy.from_toml(write(tmp_path, fixture_text(
            drop=("max_stop_distance_from",) + LAST_KEYS, what_if=False)))
    p = MappingPolicy([e], what_if="invented analysis")
    p.check_mode("mock")
    for mode in ("shadow", "paper"):
        with pytest.raises(ValueError, match="what-if-only key"):
            p.check_mode(mode)
    assert "explicit_entries" not in entry(fixture_text(drop=ALL_KEYS)).model_dump()
