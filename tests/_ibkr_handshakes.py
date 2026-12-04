"""TEST-ONLY, shared by the read-only guard's and the order guard's handshake tests: the SDK's own
handshake and nine hostile shapes. Needs the real ``ibapi``: import it only after
``pytest.importorskip("ibapi")``. Invented values only.

What ibapi 1052.1's ``EClient.connect`` sends first: ``b"API\\0"`` followed by
``comm.make_initial_msg("v%d..%d" % (MIN_CLIENT_VER, MAX_CLIENT_VER))``, i.e. one length-prefixed
frame holding ``v100..226``; it appends ``" " + connectOptions`` only when options were set, and no
allow-list of this package admits ``setConnectOptions``.
"""
from __future__ import annotations

import struct

from ibapi import comm
from ibapi.client_utils import createPlaceOrderRequestProto
from ibapi.common import PROTOBUF_MSG_ID
from ibapi.contract import Contract
from ibapi.message import OUT
from ibapi.order import Order

SDK_HANDSHAKE = b"API\0" + comm.make_initial_msg("v100..226")  # ibapi 1052.1, no connect options
PLACE_FRAME = comm.make_msg_proto(OUT.PLACE_ORDER + PROTOBUF_MSG_ID, createPlaceOrderRequestProto(
    1, Contract(), Order()).SerializeToString())  # a framed order message (invented, empty)


def _framed(body: bytes) -> bytes:
    return b"API\0" + struct.pack("!I", len(body)) + body


HOSTILE_HANDSHAKES = {
    "version-frame-then-an-order": SDK_HANDSHAKE + PLACE_FRAME,  # the review's probe
    "an-order-inside-the-version-frame": _framed(b"v100..226" + PLACE_FRAME),
    "an-order-instead-of-the-range": b"API\0" + PLACE_FRAME,
    "connect-options": b"API\0" + comm.make_initial_msg("v100..226 +PACEAPI"),
    "another-range": b"API\0" + comm.make_initial_msg("v100..999"),
    "a-trailing-nul": b"API\0" + comm.make_initial_msg("v100..226\0"),
    "the-prefix-alone": b"API\0",
    "a-length-too-short": b"API\0" + struct.pack("!I", 8) + b"v100..226",
    "a-length-too-long": b"API\0" + struct.pack("!I", 10) + b"v100..226",
}
HOSTILE_NAMES = sorted(HOSTILE_HANDSHAKES)


class RecordingRaw:
    """Stands in for the SDK Connection behind a guard: records what would reach the socket."""

    def __init__(self) -> None:
        self.sent: list[bytes] = []

    def sendMsg(self, msg: bytes) -> int:
        self.sent.append(msg)
        return len(msg)

    def isConnected(self) -> bool:
        return True
