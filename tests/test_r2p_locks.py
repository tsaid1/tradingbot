"""The locks around mode "paper" (R2P, DECIDED 72; the owner's decision to accept), SDK-free: every
other mode refuses the paper binding and any broker declaring PAPER or LIVE (so mock mode with a
what-if allowance can never reach a paper session); paper mode runs only the one experiment's
binding, from a replay file, on the committed mapping identified by content; the what-if keys stay
refused in every other mode and file. No session, no socket, invented data only."""
from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from tradingbot.execution.broker import BrokerEnvironment, BrokerError, TimeInForce
from tradingbot.execution.sim_broker import SimBroker
from tradingbot.ibkr.models import ResolvedContract
from tradingbot.ibkr_orders import caps as C
from tradingbot.ibkr_orders.broker import IbkrPaperBroker
from tradingbot.ibkr_orders.runtime_binding import IndexExitPaperBroker
from tradingbot.runtime import mock_multi_asset as M
from tradingbot.runtime import paper as P
from tradingbot.runtime.app import PAPER_MARKER, SHADOW_MARKER, _check_state_dir_mode
from tradingbot.runtime.config import ConfigError, parse_config
from tradingbot.runtime.mapping import MappingPolicy, WhatIfMappingRefused
from tradingbot.runtime.service import RuntimeService, execution_config
from tradingbot.runtime.sources import ReplayFileSource
from tradingbot.runtime.store import RuntimeStore

REPO = Path(__file__).resolve().parents[1]
FIXTURE = REPO / "fixtures" / "what_if" / "sp500_approved_setup.toml"
PAPER_MAPPING = REPO / "config" / "paper_runtime_1_sp500.toml"
OWNER_MAPPING = REPO / "config" / "instrument_mapping.toml"
ACCOUNT = "DU9990001"  # synthetic


def _contract(symbol, sec_type, con_id, exchange="SMART"):
    return ResolvedContract(con_id=con_id, symbol=symbol, sec_type=sec_type, currency="USD",
                            exchange=exchange, primary_exchange="ARCA", local_symbol=symbol,
                            min_tick=0.01, time_zone_id="US/Eastern", trading_hours="",
                            liquid_hours="")


class StubSession:
    """Just enough of an order session for a binding to be constructed (no SDK, no socket)."""

    def __init__(self, caps=C.PAPER_RUNTIME_1):
        self.caps = caps
        self.index = _contract("SPX", "IND", 9100002, "CBOE")
        self.contract = _contract("SPY", "STK", 9100001)
        self.account_id = ACCOUNT
        self.submissions_used = 0

    def resolve_index(self):
        return self.index

    def order_ids(self):
        return {}

    def journal_entries(self):  # nothing sent yet: no opening in the journal
        return ()

    def disconnect(self):
        pass


class Declares:
    """A broker stand-in that declares an environment (nothing else is ever called)."""

    def __init__(self, env):
        self._env = env

    def environment(self):
        return self._env


class LiveSource:
    """Not a replay file (a live timeline stand-in)."""
    name, realtime = "x_timeline", True


def _raw(tmp_path: Path, mode: str = "mock", mapping: Path = FIXTURE, **extra) -> dict:
    posts = tmp_path / "posts.jsonl"
    posts.touch(mode=0o600)  # paper mode reads only a private replay file
    posts.chmod(0o600)
    raw = {"mode": mode,
           "paths": {"state_dir": str(tmp_path / "state"), "halt_file": str(tmp_path / "HALT"),
                     "mapping_file": str(mapping)},
           "source": {"kind": "replay", "file": str(posts)},
           "service": dict(M.SERVICE), "policy": {**M.POLICY, "max_quote_age_seconds": 5},
           "execution": dict(M.EXECUTION)}
    if mode == "paper":
        raw["execution"]["expected_account"] = ACCOUNT
        raw["paper"] = {"order_config": str(tmp_path / "paper_orders.toml")}
    raw.update(extra)
    return raw


def _service(tmp_path, config, broker, *, source=None, **kw):
    store = RuntimeStore(config.runtime_db)
    return RuntimeService(config, source=source or ReplayFileSource(config.source.file, store),
                          broker=broker, store=store, notifier=M._Quiet(), **kw)


def binding():
    return IndexExitPaperBroker(StubSession())


# ================================================================== 1. every other mode refuses


def test_mock_mode_with_a_what_if_allowance_never_reaches_the_paper_binding(tmp_path):
    """The gap found in hand-back 1: mock mode, the what-if fixture, its allowance and a replay
    file, on the paper binding. Refused before anything is read or built."""
    config = parse_config(_raw(tmp_path), base=tmp_path)
    with pytest.raises(ValueError, match="never runs on a broker that declares PAPER"):
        _service(tmp_path, config, binding(), allow_what_if_mapping=True)


@pytest.mark.parametrize("mode", ["mock", "shadow"])
@pytest.mark.parametrize(("kind", "make", "message"), [
    ("the paper binding", binding, "declares PAPER"),
    ("a plain paper-test binding", lambda: IbkrPaperBroker(StubSession(C.PAPER_TEST_1)),
     "order-capable paper binding"),
    ("the adapter's own experiment binding", lambda: IbkrPaperBroker(StubSession(C.PAPER_TEST_3)),
     "order-capable paper binding"),
    ("a broker declaring PAPER", lambda: Declares(BrokerEnvironment.PAPER), "declares PAPER"),
    ("a broker declaring LIVE", lambda: Declares(BrokerEnvironment.LIVE), "declares LIVE"),
])
@pytest.mark.parametrize("what_if", [True, False])
def test_every_other_mode_refuses_an_order_capable_or_trading_broker(tmp_path, mode, kind, make,
                                                                      message, what_if):
    config = parse_config(_raw(tmp_path), base=tmp_path).model_copy(update={"mode": mode})
    with pytest.raises(ValueError, match=message):
        _service(tmp_path, config, make(), allow_what_if_mapping=what_if)


def test_the_simulator_and_an_undeclared_test_broker_are_unaffected(tmp_path):
    config = parse_config(_raw(tmp_path, mapping=OWNER_MAPPING), base=tmp_path)
    service = _service(tmp_path, config, SimBroker(tmp_path / "sim.sqlite3"))
    service.close()
    for mode in ("mock", "shadow"):
        assert P.order_capable_problem(mode, object()) is None  # declares nothing (test fakes)
        assert P.order_capable_problem(mode, Declares(BrokerEnvironment.SIM)) is None
    assert P.order_capable_problem("paper", binding()) is None  # paper mode: its own check


# ================================================================== 2. paper mode runs one thing


@pytest.mark.parametrize(("make", "kw", "message"), [
    (lambda tmp: SimBroker(tmp / "sim.sqlite3"), {}, "paper binding only"),
    (lambda tmp: IbkrPaperBroker(StubSession(C.PAPER_TEST_3)), {}, "paper binding only"),
    (lambda tmp: Declares(BrokerEnvironment.PAPER), {}, "paper binding only"),
    (lambda tmp: binding(), {"allow_what_if_mapping": True}, "what-if mapping never runs"),
    (lambda tmp: binding(), {"allow_candidate_lexicon": True}, "candidate lexicon never runs"),
    (lambda tmp: binding(), {"source": LiveSource()}, "local replay file only"),
])
def test_paper_mode_runs_only_the_experiment_binding_from_a_replay_file(tmp_path, make, kw,
                                                                         message):
    config = parse_config(_raw(tmp_path, "paper", PAPER_MAPPING), base=tmp_path)
    with pytest.raises(ValueError, match=message):
        _service(tmp_path, config, make(tmp_path), **kw)


@pytest.mark.parametrize("caps", [C.PAPER_TEST_1, C.PAPER_TEST_2, C.PAPER_TEST_3])
def test_the_binding_serves_paper_runtime_1_only(caps):
    with pytest.raises(BrokerError, match="paper-runtime-1"):
        IndexExitPaperBroker(StubSession(caps))
    b = binding()
    assert b.environment() is BrokerEnvironment.PAPER and b.supports_price_conditions()
    # the earlier bindings are unchanged: no declaration, no condition
    plain = IbkrPaperBroker(StubSession(caps))
    assert not plain.supports_price_conditions() and not hasattr(plain, "environment")


def test_the_paper_runs_its_committed_mapping_on_the_paper_binding(tmp_path):
    config = parse_config(_raw(tmp_path, "paper", PAPER_MAPPING), base=tmp_path)
    service = _service(tmp_path, config, binding())
    try:
        assert service.mapping.paper_experiment == P.EXPERIMENT_NAME
        assert service.mapping.what_if is None
        assert service.coordinator.config.protective_tif == TimeInForce.DAY
    finally:
        service.coordinator.close()


def test_paper_mode_refuses_any_other_mapping_file(tmp_path):
    for mapping in (FIXTURE, OWNER_MAPPING):
        config = parse_config(_raw(tmp_path, "paper", mapping), base=tmp_path)
        with pytest.raises(WhatIfMappingRefused, match="not the committed paper mapping"):
            _service(tmp_path, config, binding())


# ================================================================== 3. the config


@pytest.mark.parametrize("mode", ["mock", "shadow"])
def test_no_other_mode_takes_a_paper_table(tmp_path, mode):
    raw = _raw(tmp_path, mode, paper={"order_config": "x.toml"})
    if mode == "shadow":
        raw.update(shadow={"paper_config": "p.toml"}, source={**raw["source"], "compression": 1})
    with pytest.raises(ConfigError, match=r"\[paper\] is only accepted"):
        parse_config(raw, base=tmp_path)


@pytest.mark.parametrize(("change", "message"), [
    ({"paper": None}, "needs \\[paper\\] order_config"),
    ({"mock": {}}, "has no \\[mock\\]"),
    ({"shadow": {"paper_config": "p.toml"}}, "has no \\[shadow\\]"),
    ({"source": {"kind": "x_timeline", "author_id": "1", "token_file": "t", "client_file": "c"}},
     "local replay file only"),
    ({"risk": {"allocated_equity": "1000"}}, "takes no \\[risk\\] table"),
])
def test_the_paper_config_is_its_table_and_a_replay_file(tmp_path, change, message):
    raw = _raw(tmp_path, "paper", PAPER_MAPPING)
    for k, v in change.items():
        if v is None:
            raw.pop(k)
        else:
            raw[k] = v
    with pytest.raises(ConfigError, match=message):
        parse_config(raw, base=tmp_path)


def test_paper_mode_uses_the_bounded_exit_mode_and_no_other_mode_does(tmp_path):
    paper = execution_config(parse_config(_raw(tmp_path, "paper", PAPER_MAPPING), base=tmp_path))
    assert (paper.protective_tif, paper.exit_price_policy, paper.exit_validity_seconds) == (
        TimeInForce.DAY, "TOUCH", P.EXIT_VALIDITY_SECONDS)
    mock = execution_config(parse_config(_raw(tmp_path), base=tmp_path))
    assert (mock.protective_tif, mock.exit_price_policy, mock.exit_validity_seconds) == (
        TimeInForce.GTC, "COLLAR", None)


# ================================================================== 4. the mapping, by content


def test_the_committed_paper_mapping_is_pinned_by_content():
    assert hashlib.sha256(PAPER_MAPPING.read_bytes()).hexdigest() == P.MAPPING_SHA256
    p = P.load_mapping(PAPER_MAPPING)
    (e,) = p.entries.values()
    assert (e.sizing.units_per_signal, e.sizing.max_units, e.sizing.max_notional) == (
        1, 1, Decimal(1000))
    assert e.what_if_only_keys() == ["max_stop_distance_from", "explicit_entries",
                                     "entry_anchor.reference_price",
                                     "entry_anchor.max_reference_last_age_seconds"]
    p.check_mode("paper")
    for mode in ("mock", "shadow", "live"):
        with pytest.raises(ValueError, match="runs in runtime mode 'paper' only"):
            p.check_mode(mode)


def test_one_byte_changed_and_the_paper_mapping_is_refused(tmp_path):
    f = tmp_path / "m.toml"
    f.write_bytes(PAPER_MAPPING.read_bytes() + b" ")
    with pytest.raises(WhatIfMappingRefused, match="not the committed paper mapping"):
        P.load_mapping(f)


def test_the_what_if_fixture_stays_unloadable_by_any_service():
    with pytest.raises(WhatIfMappingRefused):
        MappingPolicy.from_toml(FIXTURE)  # every service's loader
    with pytest.raises(WhatIfMappingRefused):
        P.load_mapping(FIXTURE)  # the paper loader: another file
    data = FIXTURE.read_bytes()  # even pinned by content, a what-if file is refused
    with pytest.raises(WhatIfMappingRefused, match="what-if mapping"):
        MappingPolicy.for_paper_experiment(FIXTURE, experiment="x",
                                           sha256=hashlib.sha256(data).hexdigest())


def test_the_paper_mapping_is_refused_by_every_other_loader(tmp_path):
    with pytest.raises(WhatIfMappingRefused, match="only in a what-if mapping file"):
        MappingPolicy.from_toml(PAPER_MAPPING)
    p = MappingPolicy.from_toml(OWNER_MAPPING)
    with pytest.raises(ValueError):
        p.check_mode("paper")  # paper mode runs nothing but its committed mapping
    for plain in (MappingPolicy([]), MappingPolicy([], what_if="x")):  # no key, no entry rule
        with pytest.raises(ValueError, match="committed mapping only"):
            plain.check_mode("paper")
    with pytest.raises(ValueError, match="never a paper experiment's mapping"):
        MappingPolicy([], what_if="x", paper_experiment="y")


# ================================================================== 5. one state directory per mode


@pytest.mark.parametrize(("used_by", "mode", "refused"), [
    ("paper", "mock", True), ("paper", "shadow", True), ("mock", "paper", True),
    ("shadow", "paper", True), ("paper", "paper", False)])
def test_a_paper_state_directory_is_used_by_paper_mode_only(tmp_path, used_by, mode, refused):
    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    at = datetime(2026, 12, 16, 15, tzinfo=UTC)
    store.put("cycles", 3, at)
    if used_by == "paper":
        store.put(PAPER_MARKER, True, at)
    if used_by == "shadow":
        store.put(SHADOW_MARKER, True, at)
    config = parse_config(_raw(tmp_path), base=tmp_path).model_copy(update={"mode": mode})
    if refused:
        with pytest.raises(ConfigError, match="state_dir was used"):
            _check_state_dir_mode(config, store)
    else:
        _check_state_dir_mode(config, store)


def test_paper_mode_refuses_a_candidate_lexicon_before_any_session(tmp_path):
    from tradingbot.runtime.app import build_service
    config = parse_config(_raw(tmp_path, "paper", PAPER_MAPPING), base=tmp_path)

    def never(cfg):  # pragma: no cover - must not be reached
        raise AssertionError("a session was built")

    with pytest.raises(ConfigError, match="candidate lexicon"):
        build_service(config, allow_candidate_lexicon=True, session_factory=never)
    with pytest.raises(ConfigError, match=r"\[paper\] table"):
        build_service(replace_config(config, paper=None), session_factory=never)


def replace_config(config, **update):
    return config.model_copy(update=update)


def test_paper_runtime_1_is_paper_test_3_with_its_own_name_and_cap():
    assert C.EXPERIMENTS["paper-runtime-1"] is C.PAPER_RUNTIME_1
    assert replace(C.PAPER_RUNTIME_1, name="paper-test-3", max_submissions=13) == C.PAPER_TEST_3
    assert C.PAPER_RUNTIME_1.max_submissions == 6
    assert C.PAPER_RUNTIME_1.ref_prefix == "paper-runtime-1:"


# ================================================================== 6. the binding, SDK-free


def _sent(oid, is_more, level, group="paper-runtime-1:TB-1.OCA"):
    from tradingbot.ibkr_orders.conditions import OrderCondition
    from tradingbot.ibkr_orders.guard import ProposedOrder
    return ProposedOrder(
        order_id=oid, order_ref=f"TB-1.{oid}", account=ACCOUNT, con_id=9100001, symbol="SPY",
        sec_type="STK", currency="USD", action="SELL", quantity=Decimal(1), order_type="MKT",
        limit_price=None, stop_price=None, tif="DAY", outside_rth=False, parent_id=100,
        oca_group=group, oca_type=1,
        conditions=(OrderCondition(kind="PRICE", con_id=9100002, exchange="CBOE",
                                   is_more=is_more, price=Decimal(level), trigger_method=2),))


def _echo(p, **change):
    from tradingbot.ibkr_orders.conditions import ConditionEcho, EchoedCondition
    c = p.conditions[0]
    cond = EchoedCondition(type=1, con_id=c.con_id, exchange=c.exchange, is_more=c.is_more,
                           price=c.price, trigger_method=c.trigger_method, conjunction=True)
    fields = {"conditions": (cond,), "oca_group": p.oca_group, "oca_type": p.oca_type}
    for k, v in change.items():
        if k in ("price", "is_more", "con_id"):
            fields["conditions"] = (replace(cond, **{k: v}),)
        else:
            fields[k] = v
    return ConditionEcho(order_id=p.order_id, order_type="MKT", action="SELL", quantity="1",
                         parent_id=100, cancel_order=False, ignore_rth=False,
                         include_overnight=False, **fields)


class EchoSession(StubSession):
    """The two exits of one entry, as sent and as the broker echoed them."""

    def __init__(self):
        super().__init__()
        self.sent = {101: _sent(101, False, "6650"), 102: _sent(102, True, "6950")}
        self.echoes = {oid: _echo(p) for oid, p in self.sent.items()}
        self.working = {101: True, 102: True}
        self.placed = []

    def order_ids(self):
        return {oid: p.order_ref for oid, p in self.sent.items()}

    def sent_and_echo(self, oid):
        return self.sent.get(oid), self.echoes.get(oid), self.working.get(oid, False)

    def exit_state(self, oid):  # neither exit has reported a fill
        from tradingbot.execution.broker import OrderStatus
        return (OrderStatus.PRE_SUBMITTED if self.working.get(oid) else None), Decimal(0), None

    def place(self, specs):  # pragma: no cover - must not be reached in these tests
        self.placed.append(specs)
        raise AssertionError("nothing may be placed")

    def open_orders(self):  # the broker lists both exits, unless told otherwise
        return [_snap(oid) for oid in sorted(self.listed)]

    listed = (101, 102)


def _snap(oid, reason=""):
    from tradingbot.execution.broker import OrderStatus
    from tradingbot.ibkr_orders.records import OrderSnapshot
    return OrderSnapshot(order_id=oid, client_id=7, perm_id=oid, order_ref=f"TB-1.{oid}",
                         parent_id=100, parent_ref="TB-1", con_id=9100001, symbol="SPY",
                         sec_type="STK", currency="USD", action="SELL",
                         total_quantity=Decimal(1), order_type="MKT", limit_price=None,
                         stop_price=None, tif="DAY", status=OrderStatus.PRE_SUBMITTED,
                         raw_status="PreSubmitted", filled=Decimal(0), remaining=Decimal(1),
                         avg_fill_price=None, reason=reason,
                         updated_at=datetime(2026, 12, 16, 15, tzinfo=UTC), own=True)


def test_the_exits_carry_their_condition_only_when_the_echo_confirms_both():
    s = EchoSession()
    b = IndexExitPaperBroker(s)
    stop = b._order(_snap(101))
    assert (stop.condition.direction.value, stop.condition.trigger_price) == ("BELOW",
                                                                              Decimal(6650))
    assert stop.condition.contract.con_id == 9100002
    assert b._order(_snap(102)).condition.direction.value == "ABOVE"
    # a row the broker did not list in this read (local state): no condition
    assert b._order(_snap(101, reason="LOCAL_STATE_NOT_IN_SNAPSHOT")).condition is None
    for change in ({"price": Decimal(6600)}, {"is_more": True}, {"con_id": 1},
                   {"oca_group": "x"}, {"oca_type": 2}, {"conditions": ()}):
        s.echoes[101] = _echo(s.sent[101], **change)
        assert b._order(_snap(101)).condition is None, change
        assert b._order(_snap(102)).condition is None, change  # its pair is not confirmed
    s.echoes[101] = None  # no open-order message at all
    assert b._order(_snap(101)).condition is None
    s.echoes[101] = _echo(s.sent[101])
    s.working[102] = False  # the other exit of the pair is gone
    assert b._order(_snap(101)).condition is None
    s.working[102] = True
    s.working[101] = False  # the exit itself is no longer working by its latest callback
    assert b._order(_snap(101)).condition is None
    s.working[101] = True
    assert b._order(_snap(101)).condition is not None
    target = s.sent.pop(102)  # a group of one: not the pair that was sent
    assert b._order(_snap(101)).condition is None
    s.sent[102] = target
    s.sent[103] = _sent(103, True, "7000")  # a group of three
    assert b._order(_snap(101)).condition is None


def test_a_condition_on_anything_but_the_session_index_is_refused_before_sending():
    from tradingbot.execution.broker import (
        ConditionDirection,
        ContractRef,
        OrderIntent,
        OrderSide,
        OrderType,
        PriceCondition,
    )
    from tradingbot.models import AssetClass
    s = EchoSession()
    b = IndexExitPaperBroker(s)
    spy = ContractRef(symbol="SPY", asset_class=AssetClass.ETF, con_id=9100001)
    other = ContractRef(symbol="NDX", asset_class=AssetClass.INDEX, sec_type="IND",
                        exchange="NASDAQ", con_id=555)
    entry = OrderIntent(order_ref="TB-1", contract=spy, side=OrderSide.BUY, quantity=1,
                        order_type=OrderType.LMT, limit_price=Decimal("680.12"))
    for contract in (other, b.index_contract.model_copy(update={"con_id": None})):
        exit_ = OrderIntent(order_ref="TB-1.STP", contract=spy, side=OrderSide.SELL, quantity=1,
                            order_type=OrderType.MKT, parent_ref="TB-1", reduce_only=True,
                            condition=PriceCondition(contract=contract,
                                                     direction=ConditionDirection.BELOW,
                                                     trigger_price=Decimal(6650)))
        with pytest.raises(BrokerError, match="PRICE_CONDITION_CONTRACT"):
            b.submit(entry, [exit_])
    assert s.placed == []


def test_the_index_resolves_to_the_session_index_and_nothing_else_does():
    from tradingbot.models import AssetClass, Instrument
    b = binding()
    ref = b.resolve(Instrument(asset_class=AssetClass.INDEX, symbol="SPX", exchange="CBOE"))
    assert (ref.symbol, ref.sec_type, ref.exchange, ref.con_id) == ("SPX", "IND", "CBOE", 9100002)
    for other in (Instrument(asset_class=AssetClass.INDEX, symbol="NDX"),
                  Instrument(asset_class=AssetClass.INDEX, symbol="SPX", exchange="CME")):
        with pytest.raises(BrokerError):
            b.resolve(other)
    with pytest.raises(BrokerError, match="session's index only"):
        b.reference_quote(ref.model_copy(update={"con_id": 1}))


@pytest.mark.parametrize("tamper", ["another experiment", "declares LIVE", "declares nothing"])
def test_paper_mode_rechecks_the_binding_it_is_given(tmp_path, tamper):
    """Defence in depth: a binding whose session or declaration changed after it was built."""
    b = binding()
    if tamper == "another experiment":
        b._s.caps = C.PAPER_TEST_3
    elif tamper == "declares LIVE":
        b.environment = lambda: BrokerEnvironment.LIVE
    else:
        b.environment = None
    config = parse_config(_raw(tmp_path, "paper", PAPER_MAPPING), base=tmp_path)
    with pytest.raises(ValueError, match="paper binding only"):
        _service(tmp_path, config, b)


@pytest.mark.parametrize("experiment", ["paper-test-1", "paper-test-2", "paper-test-3"])
def test_the_assembly_refuses_an_order_config_naming_another_experiment(tmp_path, experiment):
    """Before any session is built (and before the broker SDK is imported)."""
    import os

    from tradingbot.runtime.app import build_service
    state = tmp_path / "orders-state"
    state.mkdir(mode=0o700)
    cfg = tmp_path / "paper_orders.toml"
    cfg.write_text("\n".join([
        'mode = "paper"', 'host = "127.0.0.1"', "port = 7497", "client_id = 7",
        f'account = "{ACCOUNT}"', 'tws_profile_ini = "/Users/someone/Jts/jts.ini"',
        'tws_os_user = "someone"', 'read_only_check = "config-read"',
        f'orders = "{experiment}"', f'state_dir = "{state}"']) + "\n")
    os.chmod(cfg, 0o600)

    def never(c):  # pragma: no cover - must not be reached
        raise AssertionError("a session was built")

    config = parse_config(_raw(tmp_path, "paper", PAPER_MAPPING), base=tmp_path)
    with pytest.raises(ConfigError, match=f"names '{experiment}'"):
        build_service(config, session_factory=never)


# ================================================================== 7. SPY dated by its price


def _snapshot(**over):
    from tradingbot.ibkr.models import QuoteQuality as AdapterQuality
    from tradingbot.ibkr.models import QuoteSnapshot
    base = {"con_id": 9100001, "symbol": "SPY", "bid": 680.10, "bid_size": Decimal(300), "ask": 680.12,
                "ask_size": Decimal(200), "last": 680.11, "last_size": Decimal(100), "market_data_type": 1,
                "market_data_type_name": "REALTIME", "requested_market_data_type": 1,
                "received_at": "2026-12-16T15:00:10.000+00:00", "last_trade_time": None,
                "quality": AdapterQuality.LIVE, "flags": (), "waited_ms": 10_000, "first_tick_ms": 100,
                "observed_at_monotonic": 1010.0, "bid_tick_class": "LIVE", "ask_tick_class": "LIVE",
                "bid_at_monotonic": 1009.8, "ask_at_monotonic": 1009.8,  # a SIZE change 0.2 s ago
                "bid_price_change_monotonic": 1005.0, "ask_price_change_monotonic": None}
    base.update(over)
    return QuoteSnapshot(**base)


def test_a_size_only_update_never_refreshes_a_prices_time():
    from tradingbot.execution.broker import ContractRef
    from tradingbot.execution.shadow_quotes import map_snapshot
    from tradingbot.ibkr_orders.runtime_binding import price_dated
    from tradingbot.models import AssetClass
    spy = ContractRef(symbol="SPY", asset_class=AssetClass.ETF, con_id=9100001)
    at = datetime(2026, 12, 16, 15, 0, 10, tzinfo=UTC)
    plain, _ = map_snapshot(_snapshot(), spy, at=at)  # the adapter's side time: the size change
    dated, _ = map_snapshot(price_dated(_snapshot()), spy, at=at)
    assert round((at - plain.bid_at).total_seconds(), 3) == 0.2
    # the bid's own price changed 5 s ago; the ask has had no price change since the image, whose
    # time is not kept: dated by the subscription's first tick (10 s - 0.1 s ago), never later
    assert round((at - dated.bid_at).total_seconds(), 3) == 5.0
    assert round((at - dated.ask_at).total_seconds(), 3) == 9.9
    # never later than the adapter's own side time
    fresh = price_dated(_snapshot(bid_price_change_monotonic=1009.9))
    assert fresh.bid_at_monotonic == 1009.8
    # unknown stays unknown: the strict mapping makes the quote UNAVAILABLE
    unknown, _ = map_snapshot(price_dated(_snapshot(first_tick_ms=None)), spy, at=at)
    assert unknown.quality.value == "UNAVAILABLE"


def test_the_bindings_spy_quote_is_dated_by_its_price():
    """Through ``IndexExitPaperBroker.quote`` (the gateway's and the exit pricing's read)."""
    from types import SimpleNamespace

    from tradingbot.execution.broker import ContractRef
    from tradingbot.models import AssetClass

    s = StubSession()
    s.quote = lambda contract, **kw: SimpleNamespace(attempts=(_snapshot(),), status="OK",
                                                     reason="")
    b = IndexExitPaperBroker(s)
    at = datetime(2026, 1, 2, 15, 0, 10, tzinfo=UTC)  # before any clock this runs on: the read's
    b.set_reference_time(at)  # reference time is min(now, the reference)
    q = b.quote(ContractRef(symbol="SPY", asset_class=AssetClass.ETF, con_id=9100001))
    assert round((at - q.bid_at).total_seconds(), 3) == 5.0  # not 0.2 (the size change)
    assert round((at - q.ask_at).total_seconds(), 3) == 9.9
    assert q.received_at == min(q.bid_at, q.ask_at)


@pytest.mark.parametrize("status", ["Inactive", "PendingCancel", "PendingSubmit", "Unknown"])
@pytest.mark.parametrize("which", [101, 102])
def test_an_exit_protects_only_while_presubmitted_or_submitted(status, which):
    """The review's section 3 (correction round 1, item 6): the session counts an Inactive or a
    PendingCancel order as working (open); protection never does. Either exit of the pair in any
    other state than PreSubmitted or Submitted: neither carries its condition to the core."""
    from tradingbot.execution.broker import OrderStatus
    s = EchoSession()
    b = IndexExitPaperBroker(s)
    real = s.exit_state
    mapped = OrderStatus(status) if status != "Unknown" else OrderStatus.UNKNOWN
    s.exit_state = lambda oid: (mapped, Decimal(0), None) if oid == which else real(oid)
    assert b._order(_snap(101)).condition is None
    assert b._order(_snap(102)).condition is None
    assert f"order {which}: not working" in b.echo_problems(101)
    s.exit_state = lambda oid: (OrderStatus.SUBMITTED, Decimal(0), None)  # released, live
    assert b._order(_snap(101)).condition is not None


@pytest.mark.parametrize("fault", ["a read error", "no attempt", "no report", "a malformed attempt"])
def test_every_failed_index_read_is_a_broker_error(fault):
    """Correction round 1, the review's (d): whatever fails in the index read is a BrokerError
    (the gateway then holds: UNAVAILABLE), never another exception out of the binding."""
    from types import SimpleNamespace
    s = StubSession()

    def quote(contract, **kw):
        if fault == "a read error":
            raise RuntimeError("the session's own fault")
        if fault == "no attempt":
            return SimpleNamespace(attempts=())
        if fault == "no report":
            return None
        return SimpleNamespace(attempts=(SimpleNamespace(last=6800.25),))  # no quality, no time

    s.quote = quote
    b = IndexExitPaperBroker(s)
    with pytest.raises(BrokerError, match="index quote"):
        b.reference_quote(b.index_contract)


def test_only_the_paper_assembly_reaches_the_paper_mapping_entry_points():
    """Correction round 1, the review's (d) and section 1: ``MappingPolicy(...,
    paper_experiment=...)`` and ``MappingPolicy.for_paper_experiment(..., sha256=...)`` accept
    caller-chosen values; the lock is that only ``runtime/paper.py`` (``load_mapping``, the
    committed file by its pinned digest) calls the second, and only the second builds the first.
    Every shipped Python file outside the tests is scanned."""
    import ast
    calls = []
    for folder in ("src", "scripts", "dashboard", "ops"):
        for p in (REPO / folder).rglob("*.py") if (REPO / folder).is_dir() else ():
            rel = p.relative_to(REPO).as_posix()
            for node in ast.walk(ast.parse(p.read_text(), filename=rel)):
                if not isinstance(node, ast.Call):
                    continue
                name = getattr(node.func, "attr", getattr(node.func, "id", None))
                if name == "for_paper_experiment":
                    calls.append((rel, "for_paper_experiment"))
                if any(k.arg == "paper_experiment" for k in node.keywords):
                    calls.append((rel, "paper_experiment="))
    assert sorted(calls) == [("src/tradingbot/runtime/mapping.py", "paper_experiment="),
                             ("src/tradingbot/runtime/paper.py", "for_paper_experiment")]


def test_paper_mode_refuses_a_shadow_marked_state_directory_even_unused(tmp_path):
    """Correction round 1, the review's (d): a shadow-marked state directory with no cycle run
    was accepted by paper mode (harmless, nothing recorded there); it is refused now too."""
    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.put(SHADOW_MARKER, True, datetime(2026, 12, 16, 15, tzinfo=UTC))
    assert int(store.get("cycles", 0) or 0) == 0
    config = parse_config(_raw(tmp_path), base=tmp_path).model_copy(update={"mode": "paper"})
    with pytest.raises(ConfigError, match="used in shadow mode"):
        _check_state_dir_mode(config, store)


def test_within_a_read_the_sibling_must_be_listed_too():
    """Correction round 1, the review's (d): the exit itself must be listed by the broker in this
    read, and now its pair's other exit too (it was judged by its latest callback only)."""
    s = EchoSession()
    b = IndexExitPaperBroker(s)
    rows = {int(o.broker_order_id): o for o in b.open_orders()}
    assert rows[101].condition is not None and rows[102].condition is not None
    s.listed = (101,)  # the read lists the stop, not the target
    (row,) = b.open_orders()
    assert row.condition is None
    assert "not listed" not in " ".join(b.echo_problems(101))  # outside a read: callbacks


def test_the_opening_deadline_is_the_earliest_observation_plus_its_limit():
    """Correction round 1, item 4: the send-time deadline of an opening is the earliest of the
    post's publication plus the signal-age limit, the index value's own time plus its limit, and
    the execution quote's older side plus its limit; any of them unknown: no deadline (the opening
    is refused); an index read of another reference time does not count."""
    from datetime import timedelta
    b = binding()
    b.anchor_limits = {"signal": 90.0, "index": 5.0, "quote": 3.0}
    t0 = datetime(2026, 12, 16, 15, tzinfo=UTC)

    def at(published, index, quote, reference=t0):
        b.set_reference_time(t0)
        b.set_decision(t0 - timedelta(seconds=published))
        b._index_read = (reference, None, {}, t0 - timedelta(seconds=index))
        b._spy_seen = t0 - timedelta(seconds=quote)
        return b.entry_deadline()

    assert at(88, 1, 0.5) == (t0 + timedelta(seconds=2),
                              "the post's publication + its signal-age limit")
    assert at(10, 4, 0.5) == (t0 + timedelta(seconds=1),
                              "the index value's own time + its age limit")
    assert at(10, 1, 2.5) == (t0 + timedelta(seconds=0.5),
                              "the execution quote's older side + its age limit")
    deadline, why = at(10, 1, 0.5, reference=t0 - timedelta(seconds=30))
    assert deadline is None and "the index value's own time" in why
    b._spy_seen = None
    assert b.entry_deadline()[0] is None
    b.anchor_limits = None
    assert b.entry_deadline()[0] is None


# ================================================================== the reconciliation rule's text


def _rule(broker_holds: int, ledger_holds: int, *rows):
    """``runtime.paper.working_while_flat`` on stand-ins: the broker's position in the pinned
    contract, the ledger's, and the experiment's working orders (no entry of the core works)."""
    from types import SimpleNamespace as NS
    broker = NS(experiment_orders=lambda: list(rows), experiment_contract_id=lambda: 9100001,
                positions=lambda: [NS(contract=NS(con_id=9100001), quantity=broker_holds)])
    store = NS(intents=lambda states: [], filled_quantity=lambda ref: 0)
    coordinator = NS(ledger=lambda: [NS(quantity=ledger_holds)], store=store)
    return dict(P.working_while_flat(coordinator, broker))


def _row(oid: int, action: str = "SELL"):
    ref = "TB-d5ae76e47c22c26052e9." + {101: "STP", 102: "TGT"}.get(oid, f"X{oid}")  # real-sized
    return replace(_snap(oid), order_ref=ref, action=action,
                   order_type="MKT" if action == "SELL" else "LMT")


@pytest.mark.parametrize(("broker_holds", "ledger_holds"), [(0, 1), (0, 0), (-1, 0)])
def test_the_rule_says_cancel_at_once_when_the_broker_holds_no_share(broker_holds, ledger_holds):
    """The broker holds no share (whatever the ledger says): a working sale would open a short."""
    found = _rule(broker_holds, ledger_holds, _row(101), _row(102))
    assert len(found) == 2
    for ref, text in found.items():
        oid = 101 if ref.endswith(".STP") else 102
        assert "the broker holds no share" in text and "DO NOT CANCEL" not in text
        assert f"CANCEL ORDER {oid} IN THE TWS WINDOW AT ONCE" in text[:300]  # the alert's cut


def test_the_rule_says_do_not_cancel_when_the_broker_holds_the_share_and_the_ledger_not():
    """The review of 9b41e1f (before any session, item 1): the broker HOLDS the share and the
    ledger does not. The working sales are that share's protection: the text says DO NOT CANCEL,
    that the ledger disagrees with the broker and what to check; never to cancel. A working buy
    that is not the core's entry is still named to be cancelled."""
    found = _rule(1, 0, _row(101), _row(102), _row(103, "BUY"))
    for oid in (101, 102):
        text = next(t for r, t in found.items() if r.endswith(".STP" if oid == 101 else ".TGT"))
        assert text.startswith(f"DO NOT CANCEL order {oid} ")
        assert "The ledger disagrees with the broker" in text
        assert "check this experiment's executions in TWS" in text
        assert len(text) <= 300  # the alert shows the first 300 characters
        assert "CANCEL ORDER" not in text and "short" not in text
    buy = next(t for r, t in found.items() if "order 103" in t)
    assert "CANCEL ORDER 103 IN THE TWS WINDOW" in buy


def test_the_rule_finds_nothing_when_both_hold_the_share():
    assert _rule(1, 1, _row(101), _row(102)) == {}


# ================================================================== open_orders and its parent


def test_the_open_orders_override_is_the_parents_apart_from_the_guard_and_listed():
    """The review of 9b41e1f (section 4, C3): ``IndexExitPaperBroker.open_orders`` reimplements
    ``IbkrPaperBroker.open_orders`` instead of calling it (``_listed`` must be set from the whole
    read before any row is judged, so ``super()`` cannot be used without a second read). Proved
    identical apart from that: structurally, the parent's two statements (the read, mapped to a
    ``BrokerError``; the rows mapped by ``_order``) appear unchanged in the override, around
    nothing but the look at the exits, the assignment of ``_listed`` and its reset."""
    import ast
    import inspect
    import textwrap

    def body(fn):
        return ast.parse(textwrap.dedent(inspect.getsource(fn))).body[0].body

    parent, child = body(IbkrPaperBroker.open_orders), body(IndexExitPaperBroker.open_orders)
    child = [s for s in child if not (isinstance(s, ast.Expr)  # the docstrings
                                      and isinstance(s.value, ast.Constant))]
    parent = [s for s in parent if not (isinstance(s, ast.Expr)
                                        and isinstance(s.value, ast.Constant))]
    read, rows = parent
    guard, child_read, listed, wrapped = child
    assert ast.unparse(guard) == "self._guard(acting=False)"
    assert ast.dump(child_read) == ast.dump(read)
    assert ast.unparse(listed) == ("self._listed = {s.order_id for s in snaps if s.own and "
                                   "(not s.reason)}")
    assert isinstance(wrapped, ast.Try) and [ast.dump(s) for s in wrapped.body] == [ast.dump(rows)]
    assert [ast.unparse(s) for s in wrapped.finalbody] == ["self._listed = None"]
    assert not wrapped.handlers and not wrapped.orelse


@pytest.mark.parametrize("listed", [(101, 102), (101,), ()])
def test_the_open_orders_override_answers_as_the_parent_with_the_same_listing(listed):
    """C3, behaviourally on the SDK-free stub: for every listing (both exits, one, none) the
    override's rows equal the parent's method run with ``_listed`` set to what the override
    derives from the same read; ``_listed`` is reset after the read; a failed read is the same
    ``BrokerError``."""
    from tradingbot.ibkr.errors import IbkrError
    s = EchoSession()
    s.listed = listed
    b = IndexExitPaperBroker(s)
    rows = b.open_orders()
    assert b._listed is None
    b._listed = set(listed)
    assert IbkrPaperBroker.open_orders(b) == rows
    b._listed = None

    def fails():
        raise IbkrError("the session's read failed")

    s.open_orders = fails
    with pytest.raises(BrokerError) as mine:
        b.open_orders()
    with pytest.raises(BrokerError) as theirs:
        IbkrPaperBroker.open_orders(b)
    assert str(mine.value) == str(theirs.value) and b._listed is None


# ================================================================== load_config's line endings


@pytest.mark.parametrize("data", [b"a\nb", b"a\r\nb", b"a\rb", b"a\r\r\nb\r", b"\r\n\r\n\r",
                                  b"x\n\ry\r\n", "é\rè\r\n".encode()])
def test_load_config_translates_line_endings_exactly_as_read_text_did(tmp_path, data):
    """The review of 9b41e1f (section 4, side note; C5): ``load_config`` now reads the file's
    bytes once (paper mode records their SHA-256) and replaces "\\r\\n" and "\\r" by "\\n". That is
    not a change on any mode's path: ``Path.read_text``, which it used before, decodes with
    universal newlines and gives the same text for every byte string."""
    p = tmp_path / "f.toml"
    p.write_bytes(data)
    assert p.read_text(encoding="utf-8") == data.decode("utf-8").replace("\r\n", "\n").replace(
        "\r", "\n")


@pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"])
def test_load_config_parses_every_line_ending_as_before(tmp_path, ending):
    """C5: a mock runtime config written with each line ending parses exactly as the code before
    paper mode parsed it (``tomllib.loads(path.read_text(encoding="utf-8"))``)."""
    import tomllib

    from runtime_harness import SERVICE_MAPPING, required_toml

    from tradingbot.runtime.config import load_config
    text = ('mode = "mock"\n[paths]\nstate_dir = "state"\nhalt_file = "HALT"\n'
            f'mapping_file = "{SERVICE_MAPPING}"\n[source]\nkind = "replay"\nfile = "posts.jsonl"\n'
            + required_toml() + '[mock]\nquotes = { TLT = { bid = "88.40", ask = "88.42" } }\n')
    p = tmp_path / "runtime.toml"
    p.write_bytes(text.replace("\n", ending).encode())
    before = parse_config(tomllib.loads(p.read_text(encoding="utf-8")), base=tmp_path.resolve())
    assert load_config(p).model_dump() == before.model_dump()
