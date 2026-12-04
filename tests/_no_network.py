"""TEST-ONLY: the network block every new test module of this change uses (SDK-free).

The owner's paper TWS may be listening on the paper port of this machine. A module that uses
this helper declares an autouse fixture calling ``block_network(monkeypatch)``: every socket
connect, connectionless send and name lookup then raises, whatever the code under test does.
``assert_network_blocked()`` checks the block by identity only; it calls nothing real.
"""
from __future__ import annotations

import socket

NETWORK_CALLS = (("socket.socket", "connect"), ("socket.socket", "connect_ex"),
                 ("socket.socket", "sendto"), ("socket", "create_connection"),
                 ("socket", "getaddrinfo"), ("socket", "gethostbyname"),
                 ("socket", "gethostbyname_ex"), ("socket", "gethostbyaddr"),
                 ("socket", "getnameinfo"))


def _refuse_network(*args, **kwargs):
    raise AssertionError("network access attempted in an offline test")


def _owner(where: str):
    return socket.socket if where == "socket.socket" else socket


def block_network(monkeypatch) -> None:
    for where, name in NETWORK_CALLS:
        monkeypatch.setattr(_owner(where), name, _refuse_network)


def assert_network_blocked() -> None:
    assert set(NETWORK_CALLS) == {  # by value: dropping one is seen here
        ("socket.socket", "connect"), ("socket.socket", "connect_ex"),
        ("socket.socket", "sendto"), ("socket", "create_connection"), ("socket", "getaddrinfo"),
        ("socket", "gethostbyname"), ("socket", "gethostbyname_ex"), ("socket", "gethostbyaddr"),
        ("socket", "getnameinfo")}
    for where, name in NETWORK_CALLS:
        assert getattr(_owner(where), name) is _refuse_network, f"{where}.{name} is not blocked"
