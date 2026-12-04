"""The read-only adapter's guard (``tradingbot.ibkr.session._GuardedConnection``) admits as its one
handshake exactly what the SDK's connect sends, and nothing else. Real ibapi 1052.1 over the fake
transport. Invented values; every socket connect, send and name lookup is refused (autouse)."""
from __future__ import annotations

import time

import pytest

pytest.importorskip("ibapi")

import ibapi.client
from _ibkr_fake_tws import FakeTws
from _ibkr_handshakes import (
    HOSTILE_HANDSHAKES,
    HOSTILE_NAMES,
    PLACE_FRAME,
    SDK_HANDSHAKE,
    RecordingRaw,
)
from _no_network import assert_network_blocked, block_network
from ibapi.wrapper import EWrapper
from test_ibkr_pure import GOOD

from tradingbot.ibkr import config as IC
from tradingbot.ibkr import session as S
from tradingbot.ibkr.errors import IbkrConnectionError, ReadOnlyViolation


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    block_network(monkeypatch)


def test_no_test_of_this_module_can_reach_the_network():
    assert_network_blocked()


def test_the_handshake_is_built_from_the_sdks_own_constants():
    assert S.HANDSHAKE_PREFIX == b"API\0" and S.HANDSHAKE_VERSION_RANGE == b"v100..226"
    assert SDK_HANDSHAKE == b"API\x00\x00\x00\x00\x09v100..226"
    assert S._handshake_problem(SDK_HANDSHAKE) is None
    assert all(S._handshake_problem(h) is not None for h in HOSTILE_HANDSHAKES.values())


@pytest.fixture(params=[219, 226], ids=lambda v: f"sv{v}")
def tws(monkeypatch, request):
    block_network(monkeypatch)
    server = FakeTws()
    server.server_version = request.param
    monkeypatch.setattr(ibapi.client, "Connection", server.connection_factory)
    return server


def _stub_preflight(cfg):  # the real preflight reads the local socket table; tested elsewhere
    return {"stub": True}


def test_the_read_only_sessions_connect_sends_exactly_the_sdks_handshake(tws):
    # Evidence on the fake: the bytes the real EClient.connect hands to the guard first, and no
    # connect option can be set on this client. The session still connects and reads.
    s = S.IbkrSession(IC.validate_config(GOOD), preflight=_stub_preflight, connect_timeout=2.0,
                      request_timeout=2.0, shutdown_timeout=3.0)
    s.connect()
    try:
        assert s.state is S.SessionState.READY
        assert s._client.connectOptions is None
        with pytest.raises(ReadOnlyViolation):
            s._client.setConnectOptions("+PACEAPI")
        assert len(s.positions()) == 1
    finally:
        s.disconnect()
    assert tws.wire[0] == SDK_HANDSHAKE
    assert [w for w in tws.wire if w.startswith(b"API\0")] == [SDK_HANDSHAKE]


def _sdk_builds_another_handshake(monkeypatch, client, how: str) -> None:
    """Make the SDK's own connect build a handshake that is not the SDK's default."""
    if how == "another-version-range":  # EClient.connect formats MIN/MAX_CLIENT_VER at call time
        monkeypatch.setattr(ibapi.client, "MAX_CLIENT_VER", ibapi.client.MAX_CLIENT_VER - 1)
    else:  # a connect option, set on the attribute (setConnectOptions itself is denied)
        client.connectOptions = "+PACEAPI"


@pytest.mark.parametrize("how", ["another-version-range", "a-connect-option"])
def test_a_refused_handshake_fails_the_connect_closed(tws, monkeypatch, how):
    # The session-level outcome: connect raises at once, the session is never READY, nothing at
    # all reaches the wire, and it ends closed with no thread left (not half-open until the
    # connect timeout).
    s = S.IbkrSession(IC.validate_config(GOOD), preflight=_stub_preflight, connect_timeout=10.0,
                      request_timeout=2.0, shutdown_timeout=3.0)
    _sdk_builds_another_handshake(monkeypatch, s._client, how)
    started = time.monotonic()
    with pytest.raises(IbkrConnectionError, match="API handshake refused"):
        s.connect()
    assert time.monotonic() - started < 5.0  # far inside the 10 s connect timeout
    assert s.state is S.SessionState.DISCONNECTED
    assert s.threads_alive() == [] and not s._client.isConnected()
    assert tws.wire == [] and tws.requests == []
    assert len(tws.connections) == 1 and not tws.connections[0].isConnected()
    assert s.cleanup_failures == [] and s.read_only_status == "NOT_CHECKED"


def _fresh_guard():
    client = S._ReadOnlyClient(EWrapper())
    client.serverVersion = lambda: 226  # what the guard reads to parse a frame's id
    raw = RecordingRaw()
    return S._GuardedConnection(raw, client), raw


@pytest.mark.parametrize("name", HOSTILE_NAMES)
def test_a_handshake_that_is_not_exactly_the_sdks_is_refused(name):
    guard, raw = _fresh_guard()
    with pytest.raises(ReadOnlyViolation, match="API handshake refused"):
        guard.sendMsg(HOSTILE_HANDSHAKES[name])
    assert raw.sent == [] and not guard._handshake_sent
    with pytest.raises(ReadOnlyViolation, match="out-of-order"):  # the guard keeps waiting
        guard.sendMsg(PLACE_FRAME)
    guard.sendMsg(SDK_HANDSHAKE)  # the real handshake still passes, once
    with pytest.raises(ReadOnlyViolation, match="refused at the connection"):
        guard.sendMsg(PLACE_FRAME)
    with pytest.raises(ReadOnlyViolation, match="second API handshake"):
        guard.sendMsg(SDK_HANDSHAKE)
    assert raw.sent == [SDK_HANDSHAKE]


def test_the_guard_asks_the_handshake_rule_every_guard_shares(monkeypatch):
    # Against drift: the read-only guard asks the one rule every guard shares
    # (S._handshake_problem), never a copy of it. By behaviour: with that rule's version range
    # changed in the session module ONLY, the guard refuses the SDK's own handshake and admits
    # the changed one (a copy, however written, would do neither).
    changed = SDK_HANDSHAKE.replace(b"v100..226", b"v100..227")
    monkeypatch.setattr(S, "HANDSHAKE_VERSION_RANGE", b"v100..227")
    guard, raw = _fresh_guard()
    with pytest.raises(ReadOnlyViolation, match="API handshake refused"):
        guard.sendMsg(SDK_HANDSHAKE)
    assert raw.sent == [] and not guard._handshake_sent
    guard.sendMsg(changed)
    assert raw.sent == [changed]
