"""The client id's bound with the real ibapi 1052.1: why 2**31 - 1 is refused (the SDK drops it from
START_API) and that the largest accepted id, 2**31 - 2, reaches START_API as itself through the
read-only session on the fake transport. Invented values; every socket connect, send and name
lookup is refused (autouse block)."""
from __future__ import annotations

import pytest

pytest.importorskip("ibapi")

import ibapi.client
from _ibkr_fake_tws import FakeTws
from _no_network import assert_network_blocked, block_network
from ibapi.client_utils import createStartApiRequestProto
from ibapi.const import UNSET_INTEGER
from test_ibkr_pure import GOOD

from tradingbot.ibkr import config as IC
from tradingbot.ibkr.session import IbkrSession, SessionState


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    block_network(monkeypatch)


def test_no_test_of_this_module_can_reach_the_network():
    assert_network_blocked()


def test_the_bound_is_the_sdks_unset_integer_minus_one():
    assert UNSET_INTEGER == 2**31 - 1
    assert IC.MAX_CLIENT_ID == UNSET_INTEGER - 1


def test_the_sdk_leaves_its_unset_integer_out_of_start_api():
    # The evidence for the bound: ibapi writes clientId only when isValidIntValue(clientId).
    dropped = createStartApiRequestProto(UNSET_INTEGER, "")
    assert not dropped.HasField("clientId") and dropped.clientId == 0  # TWS would read 0
    kept = createStartApiRequestProto(UNSET_INTEGER - 1, "")
    assert kept.HasField("clientId") and kept.clientId == UNSET_INTEGER - 1


@pytest.fixture(params=[219, 226], ids=lambda v: f"sv{v}")
def tws(monkeypatch, request):
    block_network(monkeypatch)
    server = FakeTws()
    server.server_version = request.param
    monkeypatch.setattr(ibapi.client, "Connection", server.connection_factory)
    return server


def _stub_preflight(cfg):  # the real preflight reads the local socket table; tested elsewhere
    return {"stub": True}


@pytest.mark.parametrize("client_id", [1, 2**31 - 2])
def test_an_accepted_client_id_reaches_start_api_as_itself(tws, client_id):
    cfg = IC.validate_config({**GOOD, "client_id": client_id})
    s = IbkrSession(cfg, preflight=_stub_preflight, connect_timeout=2.0, request_timeout=2.0,
                    shutdown_timeout=3.0)
    s.connect()
    try:
        assert s.state is SessionState.READY
    finally:
        s.disconnect()
    (start,) = [r for n, r in tws.requests if n == "START_API"]
    assert start.HasField("clientId") and start.clientId == client_id
