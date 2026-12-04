"""The order session's guard (``tradingbot.ibkr_orders.session._OrderGuardedConnection``) admits as its
one handshake exactly what the SDK's connect sends, and nothing else: a framed order message
behind the handshake never reaches the wire, never consumes a permit, and leaves no frame to pass
unchecked later. Real ibapi 1052.1 over the fake order transport. Invented values; every socket
connect, send and name lookup is refused (autouse)."""
from __future__ import annotations

import time

import pytest

pytest.importorskip("ibapi")

import ibapi.client
from _ibkr_fake_tws_orders import FakeOrderTws
from _ibkr_handshakes import (
    HOSTILE_HANDSHAKES,
    HOSTILE_NAMES,
    PLACE_FRAME,
    SDK_HANDSHAKE,
    RecordingRaw,
)
from _no_network import assert_network_blocked, block_network
from ibapi.message import OUT
from ibapi.wrapper import EWrapper
from test_ibkr_paper_orders_sdk import make

from tradingbot.ibkr.errors import IbkrConnectionError, ReadOnlyViolation
from tradingbot.ibkr.session import SessionState
from tradingbot.ibkr_orders import session as S
from tradingbot.ibkr_orders.records import OrderModeViolation

PLACE_BODY = PLACE_FRAME[8:]  # what the guard compares with a permit


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    block_network(monkeypatch)


def test_no_test_of_this_module_can_reach_the_network():
    assert_network_blocked()


@pytest.fixture(params=[219, 226], ids=lambda v: f"sv{v}")
def tws(monkeypatch, request):
    block_network(monkeypatch)
    server = FakeOrderTws()
    server.server_version = request.param
    monkeypatch.setattr(ibapi.client, "Connection", server.connection_factory)
    return server


def test_the_order_sessions_connect_sends_exactly_the_sdks_handshake(tws, tmp_path):
    # Evidence on the fake: the bytes the real EClient.connect hands to the order guard first; no
    # connect option can be set on the order client. The session still reaches order mode.
    s = make(tws, tmp_path)
    try:
        assert s.order_mode_status == "VERIFIED"
        assert s._client.connectOptions is None
        with pytest.raises(ReadOnlyViolation):
            s._client.setConnectOptions("+PACEAPI")
    finally:
        s.disconnect()
    assert tws.wire[0] == SDK_HANDSHAKE
    assert [w for w in tws.wire if w.startswith(b"API\0")] == [SDK_HANDSHAKE]


@pytest.mark.parametrize("how", ["another-version-range", "a-connect-option"])
def test_a_refused_handshake_fails_the_order_sessions_connect_closed(tws, tmp_path, monkeypatch,
                                                                     how):
    # The session-level outcome for the order session: connect raises at once, order mode is
    # never verified, nothing at all reaches the wire (no order frame can follow), and the session
    # ends closed with no thread left, not half-open until the connect timeout.
    s = make(tws, tmp_path, connect=False, connect_timeout=10.0)
    if how == "another-version-range":  # EClient.connect formats MAX_CLIENT_VER at call time
        monkeypatch.setattr(ibapi.client, "MAX_CLIENT_VER", ibapi.client.MAX_CLIENT_VER - 1)
    else:  # a connect option, set on the attribute (setConnectOptions itself is denied)
        s._client.connectOptions = "+PACEAPI"
    started = time.monotonic()
    with pytest.raises(IbkrConnectionError, match="API handshake refused"):
        s.connect()
    assert time.monotonic() - started < 5.0  # far inside the 10 s connect timeout
    assert s.state is SessionState.DISCONNECTED and s.order_mode_status == "NOT_CHECKED"
    assert s.threads_alive() == [] and not s._client.isConnected()
    assert tws.wire == [] and tws.requests == [] and s.order_frames_sent == 0
    assert len(tws.connections) == 1 and not tws.connections[0].isConnected()
    assert s.cleanup_failures == []


def _fresh_order_guard():
    client = S._OrderClient(EWrapper())
    client.serverVersion = lambda: 226  # what the guard reads to accept a protobuf frame
    raw = RecordingRaw()
    return S._OrderGuardedConnection(raw, client), raw


def test_a_handshake_carrying_a_framed_order_is_refused_and_consumes_no_permit():
    # The review's case. A one-shot permit exists for exactly the smuggled frame's bytes, so the
    # only thing that can stop it is the handshake check.
    guard, raw = _fresh_order_guard()
    S._issue_permit(guard, OUT.PLACE_ORDER, PLACE_BODY)
    with pytest.raises(OrderModeViolation, match="API handshake refused"):
        guard.sendMsg(SDK_HANDSHAKE + PLACE_FRAME)
    assert raw.sent == [] and not guard._handshake_sent  # nothing reached the wire
    assert S._PERMITS[guard._token] == [(OUT.PLACE_ORDER, PLACE_BODY)]  # no permit consumed
    with pytest.raises(OrderModeViolation, match="out-of-order"):  # no later frame slips by
        guard.sendMsg(PLACE_FRAME)
    assert S._PERMITS[guard._token] == [(OUT.PLACE_ORDER, PLACE_BODY)]
    guard.sendMsg(SDK_HANDSHAKE)  # the real handshake still passes
    # the permitted frame now meets the guard's own checks (no contract pinned here: refused)
    with pytest.raises(OrderModeViolation, match="refused at the wire"):
        guard.sendMsg(PLACE_FRAME)
    assert raw.sent == [SDK_HANDSHAKE]


@pytest.mark.parametrize("name", HOSTILE_NAMES)
def test_a_handshake_that_is_not_exactly_the_sdks_is_refused(name):
    guard, raw = _fresh_order_guard()
    with pytest.raises(OrderModeViolation, match="API handshake refused"):
        guard.sendMsg(HOSTILE_HANDSHAKES[name])
    assert raw.sent == [] and not guard._handshake_sent
    with pytest.raises(OrderModeViolation, match="out-of-order"):  # the guard keeps waiting
        guard.sendMsg(PLACE_FRAME)
    guard.sendMsg(SDK_HANDSHAKE)  # the real handshake still passes, once
    with pytest.raises(OrderModeViolation, match="without a guard permit"):
        guard.sendMsg(PLACE_FRAME)
    with pytest.raises(OrderModeViolation, match="second API handshake"):
        guard.sendMsg(SDK_HANDSHAKE)
    assert raw.sent == [SDK_HANDSHAKE]


def test_the_guard_asks_the_handshake_rule_every_guard_shares(monkeypatch):
    # Against drift: the order guard asks the one rule every guard shares
    # (tradingbot.ibkr.session._handshake_problem), never a copy of it. By behaviour: with that
    # rule's version range changed in the read-only session module ONLY, the order guard refuses
    # the SDK's own handshake and admits the changed one (a copy, however written, would do
    # neither).
    from tradingbot.ibkr import session as RS
    changed = SDK_HANDSHAKE.replace(b"v100..226", b"v100..227")
    monkeypatch.setattr(RS, "HANDSHAKE_VERSION_RANGE", b"v100..227")
    guard, raw = _fresh_order_guard()
    with pytest.raises(OrderModeViolation, match="API handshake refused"):
        guard.sendMsg(SDK_HANDSHAKE)
    assert raw.sent == [] and not guard._handshake_sent
    guard.sendMsg(changed)
    assert raw.sent == [changed]
