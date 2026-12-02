"""paper-test-3's order path with the REAL ibapi 1052.1: the SDK facts taken from its source, the
seam (``index_orders``: the SDK order with its condition and group, the echo read back), the wire
check, and the order session on the fake transport (``tests/_ibkr_fake_tws_spx.py``). No socket
is opened. Invented data only."""
from __future__ import annotations

import inspect
from dataclasses import replace
from decimal import Decimal

import pytest

pytest.importorskip("ibapi")

from _ibkr_fake_tws_spx import SPX_CON_ID, SPY_CON_ID, spx_tws
from _ibkr_paper_testing import OfflineTestSession
from ibapi.contract import Contract
from ibapi.decoder_utils import decodeOrder
from ibapi.order import Order
from ibapi.order_condition import OrderCondition as SdkOrderCondition
from ibapi.order_condition import PriceCondition
from ibapi.protobuf.PlaceOrderRequest_pb2 import PlaceOrderRequest
from test_ibkr_paper_orders_pure import write_cfg
from test_ibkr_paper_test_3_guard import cond, entry, exit_

from tradingbot.ibkr import errors as E
from tradingbot.ibkr_orders import caps as C
from tradingbot.ibkr_orders import session as S
from tradingbot.ibkr_orders.conditions import (
    ABOVE,
    BELOW,
    IndexTrigger,
    echo_differences,
    index_exit_spec,
)
from tradingbot.ibkr_orders.config import load_order_config
from tradingbot.ibkr_orders.counter import init_journal
from tradingbot.ibkr_orders.guard import RefusalReason
from tradingbot.ibkr_orders.index_orders import (
    place_request,
    price_condition,
    read_echo,
    sdk_order,
)
from tradingbot.ibkr_orders.records import (
    AmendRejected,
    OrderModeViolation,
    OrderRefused,
    OrderSpec,
    PartialBracket,
)

D = Decimal
R = RefusalReason


# --- the SDK facts, from the SDK's own source ----------------------------------------------------
def test_the_sdk_constants_are_the_sdks():
    assert SdkOrderCondition.Price == C.PRICE_CONDITION_TYPE
    assert PriceCondition.TriggerMethodEnum.Last == C.TRIGGER_METHOD_LAST
    assert PriceCondition.TriggerMethodEnum.toStr(C.TRIGGER_METHOD_LAST) == "Last"
    src = inspect.getsource(Order.__init__)
    assert f"{C.OCA_CANCEL_WITH_BLOCK} = CANCEL_WITH_BLOCK" in src  # the comment is the only source
    # isMore True reads ">=", False "<=" (OperatorCondition.__str__)
    assert ">=" in str(PriceCondition(2, SPX_CON_ID, "CBOE", True, 1.0))
    assert "<=" in str(PriceCondition(2, SPX_CON_ID, "CBOE", False, 1.0))


# --- the seam: the SDK order and the echo -----------------------------------------------------------
def _round_trip(req: PlaceOrderRequest) -> Order:
    """What the SDK's decoder makes of the same order message (as for an open-order echo)."""
    return decodeOrder(req.orderId, req.contract, req.order)


def test_the_index_exit_becomes_the_sdks_conditional_market_sell():
    a = exit_()
    o = sdk_order(a, "paper-test-3:TB-3.BELOW")
    assert (o.action, o.orderType, o.tif, o.parentId) == ("SELL", "MKT", "DAY", 100)
    assert o.ocaGroup == "paper-test-3:TB-3.OCA" and o.ocaType == C.OCA_CANCEL_WITH_BLOCK
    (pc,) = o.conditions
    assert isinstance(pc, PriceCondition)
    assert (pc.conId, pc.exchange, pc.isMore, pc.price, pc.triggerMethod) == (
        cond().con_id, "CBOE", False, 6698.25, 2)
    assert o.conditionsCancelOrder is False and o.conditionsIgnoreRth is False
    req = place_request(101, Contract(), o, transmit=True, outside_rth=False)
    po = req.order
    assert not po.HasField("lmtPrice") and not po.HasField("auxPrice")
    for name in ("transmit", "outsideRth", "conditionsCancelOrder", "conditionsIgnoreRth"):
        assert po.HasField(name), name  # explicit presence
    assert not po.HasField("conditionsIncludeOvernight")  # left absent (server version < 226)
    assert po.conditionsCancelOrder is False and po.conditionsIgnoreRth is False
    (c,) = po.conditions
    assert (c.type, c.conId, c.exchange, c.isMore, c.price, c.triggerMethod) == (
        1, cond().con_id, "CBOE", False, 6698.25, 2)
    echo = read_echo(101, _round_trip(req))
    assert echo_differences(a, echo) == ()
    assert echo.conditions[0].price == D("6698.25")


def test_a_plain_order_gets_no_condition_fields():
    p = entry()
    req = place_request(100, Contract(), sdk_order(p, "paper-test-3:TB-3"), transmit=False,
                        outside_rth=False)
    assert not len(req.order.conditions)
    assert not req.order.HasField("conditionsCancelOrder")
    assert req.order.HasField("transmit") and req.order.transmit is False


def test_another_condition_kind_is_never_built_or_dropped():
    with pytest.raises(ValueError):
        price_condition(cond(kind="TIME"))
    with pytest.raises(ValueError):
        sdk_order(exit_(conditions=(cond(), cond(kind="TIME"))), "x")


def test_the_echo_reader_keeps_what_it_cannot_read_as_a_difference():
    a = exit_()
    req = place_request(101, Contract(), sdk_order(a, "r"), transmit=True, outside_rth=False)
    req.order.conditions[0].ClearField("isMore")  # the broker sent no direction
    decoded = _round_trip(req)
    assert decoded.conditions[0].isMore is None  # the SDK leaves its constructor default
    diffs = echo_differences(a, read_echo(101, decoded))
    assert any("direction" in d for d in diffs)
    req2 = place_request(101, Contract(), sdk_order(a, "r"), transmit=True, outside_rth=False)
    req2.order.conditions[0].type = 3  # a time condition
    diffs = echo_differences(a, read_echo(101, _round_trip(req2)))
    assert any("type" in d for d in diffs)


# --- the wire check ------------------------------------------------------------------------------
def _req(p, *, prefix="paper-test-3:", index=SPX_CON_ID, con=SPY_CON_ID):
    c = Contract()
    c.conId, c.symbol, c.secType, c.currency, c.exchange = con, "SPY", "STK", "USD", "SMART"
    req = place_request(p.order_id, c, sdk_order(p, prefix + p.order_ref),
                        transmit=p.transmit, outside_rth=False)
    req.order.account = "DU9990001"
    return req


POLICY3 = ("DU9990001", SPY_CON_ID, C.PAPER_TEST_3, SPX_CON_ID)


def test_the_wire_passes_the_guarded_exit_and_the_entry():
    for p in (entry(), exit_(), exit_(102, ABOVE, "6902.25"), entry(conditions=(cond(ABOVE),))):
        assert S._wire_check(_req(p), POLICY3) == [], p


@pytest.mark.parametrize("tamper", [
    "two conditions", "other index", "index not resolved", "cancel order true",
    "ignore rth true", "flag absent", "no direction", "other trigger", "market buy",
    "market without condition", "market with a limit", "group without prefix", "group type",
    "other condition type", "include overnight true"])
def test_the_wire_refuses_what_the_guard_would(tamper):
    p = exit_()
    req = _req(p)
    o = req.order
    policy = POLICY3
    if tamper == "two conditions":
        o.conditions.add().CopyFrom(o.conditions[0])
    elif tamper == "other index":
        o.conditions[0].conId = SPX_CON_ID + 1
    elif tamper == "index not resolved":
        policy = POLICY3[:3]
    elif tamper == "cancel order true":
        o.conditionsCancelOrder = True
    elif tamper == "ignore rth true":
        o.conditionsIgnoreRth = True
    elif tamper == "flag absent":
        o.ClearField("conditionsCancelOrder")
    elif tamper == "no direction":
        o.conditions[0].ClearField("isMore")
    elif tamper == "other trigger":
        o.conditions[0].triggerMethod = 0
    elif tamper == "market buy":
        o.action = "BUY"
    elif tamper == "market without condition":
        del o.conditions[:]
    elif tamper == "market with a limit":
        o.lmtPrice = 600.0
    elif tamper == "group without prefix":
        o.ocaGroup = "TB-3.OCA"
    elif tamper == "group type":
        o.ocaType = 2
    elif tamper == "other condition type":
        o.conditions[0].type = 3
    elif tamper == "include overnight true":
        o.conditionsIncludeOvernight = True
    assert S._wire_check(req, policy), tamper


def test_the_wire_still_refuses_any_condition_for_the_earlier_experiments():
    req = _req(entry(conditions=(cond(ABOVE),)), prefix="paper-test-1:")
    req.contract.symbol, req.contract.conId = "TLT", 15547841
    problems = S._wire_check(req, ("DU9990001", 15547841, C.PAPER_TEST_1))
    assert "order field conditions differs from the SDK default" in problems


# --- the session on the fake ---------------------------------------------------------------------
@pytest.fixture
def tws(monkeypatch):
    return spx_tws(monkeypatch)


def make(tmp_path, *, connect=True, index=True, experiment="paper-test-3"):
    cfg = load_order_config(write_cfg(tmp_path, orders=experiment))
    init_journal(cfg.state_dir, cfg.experiment, cfg.connection.masked_account())
    s = OfflineTestSession(cfg)
    if connect:
        s.connect()
        if index:
            s.resolve_index()
    return s


def bracket_specs(ref="TB-S", low="6596.24", high="7004.26"):
    return [OrderSpec(ref, "BUY", 1, "LMT", limit_price=D("612.09")),
            index_exit_spec(f"{ref}.STOP", 1, direction=BELOW, level=D(low)),
            index_exit_spec(f"{ref}.TARGET", 1, direction=ABOVE, level=D(high))]


def test_the_session_resolves_spy_on_arca_and_exactly_one_spx(tws, tmp_path):
    s = make(tmp_path)
    try:
        assert s.contract.con_id == SPY_CON_ID and s.contract.primary_exchange == "ARCA"
        assert s.index.con_id == SPX_CON_ID and s.index.sec_type == "IND"
        q = [r for n, r in tws.requests if n == "REQ_CONTRACT_DATA"]
        assert q[0].contract.primaryExch == "ARCA"
        assert (q[1].contract.symbol, q[1].contract.secType, q[1].contract.exchange) == (
            "SPX", "IND", "CBOE")
    finally:
        s.disconnect()


@pytest.mark.parametrize(("matches", "error"), [(0, E.ContractNotFound),
                                                (2, E.AmbiguousContract)])
def test_no_or_several_index_matches_refuse(tws, tmp_path, matches, error):
    tws.index_matches = matches
    s = make(tmp_path, index=False)
    try:
        with pytest.raises(error):
            s.resolve_index()
        assert s.index is None
        with pytest.raises(OrderRefused) as exc:  # no index: no conditional order
            s.place(bracket_specs())
        assert exc.value.refusal.reason == R.CONDITION_CONTRACT
        assert tws.count("PLACE_ORDER") == 0
    finally:
        s.disconnect()


def test_a_conditional_bracket_goes_out_as_guarded_and_is_echoed(tws, tmp_path):
    s = make(tmp_path)
    try:
        snaps = s.place(bracket_specs())
        parent, low, high = tws.placed()
        assert parent.order.transmit is False and high.order.transmit is True
        for child, is_more, level in ((low, False, 6596.24), (high, True, 7004.26)):
            (c,) = child.order.conditions
            assert (c.conId, c.isMore, c.price, c.triggerMethod) == (SPX_CON_ID, is_more,
                                                                     level, 2)
            assert child.order.orderType == "MKT" and child.order.parentId == parent.orderId
            assert child.order.ocaGroup == "paper-test-3:TB-S.OCA"
            assert child.order.ocaType == 1
        assert [x.status.value for x in snaps] == ["Submitted", "PreSubmitted", "PreSubmitted"]
        assert s.submissions_used == 3
        sent = {t.order_id: t.proposed for t in s._tracks.values() if t.proposed}
        for oid in (snaps[1].order_id, snaps[2].order_id):
            assert echo_differences(sent[oid], s._tracks[oid].echo) == ()
        assert len(s.market_quote_reads) == 1 and s.market_quote_reads[0]["live"]
        diag = s.diagnostics()
        assert diag["condition_echoes"] and diag["market_quote_reads"]
        wire = [w for w in diag["wire"] if w["msg"] == "openOrder" and w.get("conditions")]
        assert wire and "conditionsCancelOrder" in wire[0]["present"]
    finally:
        s.disconnect()


def _values(s, oid):
    return [(v["valued_at"], v["price"], v["decision"]) for v in s.market_values
            if v["order_id"] == oid]


def test_without_a_live_quote_the_exits_go_out_valued_at_their_parents_limit(tws, tmp_path):
    """B2: a protective market SELL is never refused solely for want of a quote. The guard and
    its re-check just before the frame value each exit alike (both recorded)."""
    s = make(tmp_path)
    try:
        tws.spy_market_data_type = 3  # delayed: not a usable quote
        snaps = s.place(bracket_specs())
        assert tws.count("PLACE_ORDER") == 3 and s.submissions_used == 3
        assert s.market_quote_reads[-1]["live"] is False
        for child in snaps[1:]:
            assert _values(s, child.order_id) == [("its BUY parent's limit", "612.09", "ALLOW")] * 2
        assert s.diagnostics()["market_values"]
        # a stand-alone index exit with nothing held: no value, no order
        with pytest.raises(OrderRefused) as exc:
            s.place([index_exit_spec("TB-ALONE", 1, direction=BELOW, level=D("6596.24"))])
        assert exc.value.refusal.reason == R.MARKET_PRICE_UNKNOWN
        assert tws.count("PLACE_ORDER") == 3
    finally:
        s.disconnect()


def test_with_a_live_quote_the_exits_are_valued_at_the_bid(tws, tmp_path):
    s = make(tmp_path)
    try:
        snaps = s.place(bracket_specs())
        assert _values(s, snaps[1].order_id) == [("the live bid", "680.1", "ALLOW")] * 2
    finally:
        s.disconnect()


def test_an_empty_quote_report_is_no_quote_never_an_index_error(tws, tmp_path, monkeypatch):
    from tradingbot.ibkr.models import QuoteReport
    s = make(tmp_path)
    try:
        monkeypatch.setattr(s, "quote", lambda c, market_data_type=3: QuoteReport(
            attempts=(), status="NO_QUOTE", reason="invented"))
        mq, rec = s.market_quote()
        assert mq.live is False and mq.bid is None and mq.ask is None
        assert rec["problem"] == "the quote report has no attempt" and rec["live"] is False
        snaps = s.place(bracket_specs())  # the exits: valued at their parent's limit
        assert _values(s, snaps[1].order_id)[0][0] == "its BUY parent's limit"
    finally:
        s.disconnect()


def test_a_quote_read_that_fails_counts_as_no_quote(tws, tmp_path, monkeypatch):
    s = make(tmp_path)
    try:
        def broken(self):
            raise E.IbkrTimeout("no quote (invented)")

        monkeypatch.setattr(OfflineTestSession, "market_quote", broken)
        snaps = s.place(bracket_specs())
        assert "IbkrTimeout" in s.market_quote_reads[-1]["error"]
        assert _values(s, snaps[2].order_id)[0][0] == "its BUY parent's limit"
    finally:
        s.disconnect()


def test_without_a_live_quote_an_amendment_and_a_restored_exit_are_valued(tws, tmp_path):
    """The raise and the trigger of a held share's exit: at the entry's limit (a bracket child);
    the protection placed again (no parent): at this experiment's own entry fill price."""
    s = make(tmp_path)
    try:
        snaps = s.place(bracket_specs())
        tws.fill(snaps[0].order_id, 1, 612.05)  # the entry fills below its limit
        assert _until(lambda: s._entry_fill_price() == D("612.05"))
        tws.spy_market_data_type = 3
        low = snaps[1].order_id
        s.modify_condition(low, level=D("6606.24"))
        assert _values(s, low)[-1] == ("its BUY parent's limit", "612.09", "ALLOW")
        for k in (snaps[1].order_id, snaps[2].order_id):
            s.cancel(k)
        alone = s.place([index_exit_spec("TB-S.STP1", 1, direction=BELOW,
                                         level=D("6606.24"))])[0]
        assert _values(s, alone.order_id) == [("this experiment's entry fill price", "612.05",
                                               "ALLOW")] * 2
        assert tws.placed()[-1].order.orderType == "MKT" and not tws.placed()[-1].order.parentId
    finally:
        s.disconnect()


def test_the_entry_fill_price_is_this_experiments_highest_buy(tws, tmp_path):
    s = make(tmp_path)
    try:
        assert s._entry_fill_price() is None
        snaps = s.place(bracket_specs())
        tws.fill(snaps[0].order_id, 1, 612.05)
        assert _until(lambda: s._entry_fill_price() == D("612.05"))
        tws.set_index(1.0)  # the stop exit sells the share: a SELL never counts
        assert _until(lambda: any(e.side == "SELL" for e in s._execs.values()))
        assert s._entry_fill_price() == D("612.05")
    finally:
        s.disconnect()


def _until(pred, seconds=3.0):
    import time
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


def test_a_condition_level_amendment_is_echoed_and_counted(tws, tmp_path):
    s = make(tmp_path)
    try:
        snaps = s.place(bracket_specs())
        with pytest.raises(OrderRefused) as exc:  # a plain order has no condition to amend
            s.modify_condition(snaps[0].order_id, level=D("1"))
        assert exc.value.refusal.reason == R.CONDITIONAL_MODIFICATION_INVALID
        tws.fill(snaps[0].order_id, 1, tws.ask)  # the entry fills: the exits wait for the index
        low = snaps[1].order_id
        before = s.submissions_used
        out = s.modify_condition(low, level=D("6606.24"))
        assert s.submissions_used == before + 1
        assert out.order_id == low and s._tracks[low].echo.conditions[0].price == D("6606.24")
        amended = tws.placed()[-1]
        assert amended.orderId == low and amended.order.conditions[0].price == 6606.24
        assert amended.order.ocaGroup == "paper-test-3:TB-S.OCA"
        assert amended.order.conditions[0].isMore is False and amended.order.orderType == "MKT"
    finally:
        s.disconnect()


def test_no_amendment_frame_once_a_sibling_exit_has_reported_a_fill(tws, tmp_path, monkeypatch):
    """The review's hardening of the trigger: between the guard's evaluation of an amendment (its
    reads: the state, a quote) and the re-check immediately before the frame, the target exit
    fills and the broker does NOT cancel the stop exit. The re-check (under the lock the fill
    callbacks need) refuses: no frame, nothing counted, the guard not even asked again."""
    s = make(tmp_path)
    try:
        tws.oca_broker_cancels = False
        snaps = s.place(bracket_specs())
        entry, low, high = (x.order_id for x in snaps)
        tws.fill(entry, 1, tws.ask)
        assert _until(lambda: s._tracks[entry].filled == 1)
        real, calls = s._evaluate, []

        def evaluate(*args, **kwargs):
            decision = real(*args, **kwargs)
            calls.append(repr(decision))
            if len(calls) == 1:  # the guard allowed it; the target sells before the frame
                tws.fill(high, 1, tws.bid)
                assert _until(lambda: any(e.order_id == high for e in s._execs.values()))
            return decision

        monkeypatch.setattr(s, "_evaluate", evaluate)
        used, frames = s.submissions_used, tws.count("PLACE_ORDER")
        with pytest.raises(OrderRefused) as exc:
            s.modify_condition(low, level=D("6606.24"))
        assert exc.value.refusal.reason == R.CONDITIONAL_MODIFICATION_INVALID
        assert f"order {high}, a sibling of order {low}" in exc.value.refusal.detail
        assert calls == ["ALLOW"]  # the re-check refused before the guard's second evaluation
        assert s.submissions_used == used and tws.count("PLACE_ORDER") == frames
        assert s._sibling_fill(s._tracks[low].proposed) == high
        assert s._sibling_fill(s._tracks[entry].proposed) is None  # no parent: no sibling
    finally:
        s.disconnect()


def test_an_amendment_the_broker_refuses_leaves_the_original(tws, tmp_path):
    s = make(tmp_path)
    try:
        snaps = s.place(bracket_specs())
        tws.fill(snaps[0].order_id, 1, tws.ask)
        tws.modify_error = (201, "Order rejected - reason: invented")
        with pytest.raises(AmendRejected):
            s.modify_condition(snaps[1].order_id, level=D("6606.24"))
    finally:
        s.disconnect()


def test_a_frame_that_differs_from_the_guarded_order_is_refused_at_the_wire(tws, tmp_path,
                                                                            monkeypatch):
    """A builder bug (here: the wrong index) passes the guard's record but not the wire."""
    s = make(tmp_path)
    try:
        real = S.sdk_order

        def wrong(p, ref):
            o = real(p, ref)
            for c in o.conditions:
                c.conId = SPX_CON_ID + 1
            return o

        monkeypatch.setattr(S, "sdk_order", wrong)
        with pytest.raises(PartialBracket) as exc:
            s.place(bracket_specs())
        cause = exc.value.__cause__
        assert isinstance(cause, OrderModeViolation), cause
        assert "PLACE_ORDER refused at the wire" in str(cause)
        assert tws.count("PLACE_ORDER") == 1  # the entry, held (transmit false); no exit
        assert tws.count("CANCEL_ORDER") == 1  # the session cancels the entry
        assert s.submissions_used == 2  # journaled before the frame: counted, never re-sent
    finally:
        s.disconnect()


@pytest.mark.parametrize("experiment", ["paper-test-1", "paper-test-2"])
def test_the_earlier_experiments_never_send_a_condition(monkeypatch, tmp_path, experiment):
    import ibapi.client
    from _ibkr_fake_tws_orders import FakeOrderTws
    server = FakeOrderTws()
    server.server_version = 226
    monkeypatch.setattr(ibapi.client, "Connection", server.connection_factory)
    s = make(tmp_path, index=False, experiment=experiment)
    try:
        with pytest.raises(OrderRefused) as exc:
            s.place([OrderSpec("TB-1", "BUY", 1, "LMT", limit_price=D("80.00"),
                               index_triggers=(IndexTrigger(ABOVE, D("7000.00")),))])
        assert exc.value.refusal.reason == R.CONDITION_NOT_ALLOWED
        with pytest.raises(OrderRefused) as exc:
            s.place([OrderSpec("TB-2", "SELL", 1, "MKT")])
        assert exc.value.refusal.reason == R.MARKET_ORDER
        with pytest.raises(E.SessionStateError):
            s.resolve_index()
        assert server.count("PLACE_ORDER") == 0 and "REQ_MKT_DATA" not in server.names()
        assert "condition_echoes" not in s.diagnostics()
    finally:
        s.disconnect()


def test_the_seam_signatures_are_the_documented_ones():
    """docs: orchestration/paper3/INTERFACE.md. A change here is told to the lead first."""
    from tradingbot.ibkr_orders import conditions, guard, index_orders
    sig = {n: str(inspect.signature(f)) for n, f in (
        ("index_exit_spec", conditions.index_exit_spec),
        ("echo_differences", conditions.echo_differences),
        ("sdk_order", index_orders.sdk_order), ("place_request", index_orders.place_request),
        ("read_echo", index_orders.read_echo), ("order_guard", guard.order_guard),
        ("modify_condition", S.PaperOrderSession.modify_condition),
        ("resolve_index", S.PaperOrderSession.resolve_index),
        ("market_quote", S.PaperOrderSession.market_quote))}
    assert sig == {
        "index_exit_spec": "(order_ref: 'str', quantity: 'int', *, direction: 'str', "
                           "level: 'Decimal') -> 'OrderSpec'",
        "echo_differences": "(sent: 'ProposedOrder', echo: 'ConditionEcho | None') -> "
                            "'tuple[str, ...]'",
        "sdk_order": "(p: 'ProposedOrder', wire_ref: 'str') -> 'Order'",
        "place_request": "(order_id: 'int', contract: 'Contract', order: 'Order', *, "
                         "transmit: 'bool', outside_rth: 'bool') -> 'PlaceOrderRequest'",
        "read_echo": "(order_id: 'int', order: 'Order', present: 'tuple[str, ...]' = ()) -> "
                     "'ConditionEcho'",
        "order_guard": "(order: 'ProposedOrder', ctx: 'GuardContext') -> 'Allow | Refusal'",
        "modify_condition": "(self, order_id: 'int', *, level: 'Decimal') -> 'OrderSnapshot'",
        "resolve_index": "(self) -> 'ResolvedContract'",
        "market_quote": "(self) -> 'tuple[MarketQuote, dict]'"}
    assert replace(exit_(), conditions=()).conditions == ()
