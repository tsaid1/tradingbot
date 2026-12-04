"""The client id's range, 1..2**31 - 2 (``tradingbot.ibkr.config.MAX_CLIENT_ID``), in the connection
validation, in the private-file loader and in order mode. SDK-free. Invented values only; every
socket connect, send and name lookup is refused (autouse block), and no file under ~/.config is read.

Why the bound: 2**31 - 1 is the SDK's "unset" integer (``ibapi.const.UNSET_INTEGER``). The SDK
leaves it out of START_API, and TWS then reads client id 0, the client of the owner's manual
orders (the SDK evidence is in test_ibkr_client_id_bound_sdk.py)."""
from __future__ import annotations

import os

import pytest
from _no_network import assert_network_blocked, block_network
from test_ibkr_paper_orders_pure import write_cfg
from test_ibkr_pure import GOOD, _toml

from tradingbot.ibkr import config as IC
from tradingbot.ibkr.errors import ConfigInvalid
from tradingbot.ibkr_orders.config import load_order_config

ACCEPTED = (1, 2**31 - 2)
REFUSED = (0, -1, 2**31 - 1, 2**31)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    block_network(monkeypatch)


def test_no_test_of_this_module_can_reach_the_network():
    assert_network_blocked()


def test_the_bound_is_one_below_the_sdks_unset_integer():
    assert IC.MAX_CLIENT_ID == 2**31 - 2 == 2147483646


@pytest.mark.parametrize("value", ACCEPTED)
def test_the_boundaries_are_accepted(value):
    assert IC.validate_config({**GOOD, "client_id": value}).client_id == value


@pytest.mark.parametrize("value", REFUSED)
def test_every_value_outside_the_range_is_refused(value):
    with pytest.raises(ConfigInvalid) as ei:
        IC.validate_config({**GOOD, "client_id": value})
    text = str(ei.value)
    assert "1..2147483646" in text  # the refusal states the new range
    assert "2147483647 is the SDK's unset integer" in text and "1..2147483647" not in text


def _private_file(tmp_path, client_id):
    path = tmp_path / "paper.toml"
    path.write_text(_toml({**GOOD, "client_id": client_id}))
    os.chmod(path, 0o600)
    return path


@pytest.mark.parametrize("value", ACCEPTED + REFUSED)
def test_the_private_file_loader_applies_the_bound(tmp_path, value):
    path = _private_file(tmp_path, value)
    if value in ACCEPTED:
        assert IC.load_config(path).client_id == value
    else:
        with pytest.raises(ConfigInvalid):
            IC.load_config(path)


@pytest.mark.parametrize("value", ACCEPTED + REFUSED)
def test_order_mode_applies_the_same_bound(tmp_path, value):
    # The order loader validates its connection keys with the same validate_config
    # (ibkr_orders/config.py, _validate_order_config): order mode refuses the value too.
    path = write_cfg(tmp_path, client_id=value)
    if value in ACCEPTED:
        assert load_order_config(path).connection.client_id == value
    else:
        with pytest.raises(ConfigInvalid, match=r"1\.\.2147483646"):
            load_order_config(path)
