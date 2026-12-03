"""The offline REHEARSAL of the paper portfolio session's first route (tests/pf_rehearsal.py) as a
test: through the runtime's own assembly in mode "paper" on the FAKE SDK session, two ideas of
several shares sized from a fake balance of one million, an addition, a reduction, stops amended at
the broker, a restart and a reconnect in the middle, one idea closed by the publisher and one by its
stop, flat and reconciled, the campaign journal continuous, the round-trip count. No socket, no
private file, no real post. Requires the real ``ibapi``."""
from __future__ import annotations

import pytest

pytest.importorskip("ibapi")

import pf_rehearsal as R


def test_the_tlt_route_rehearsed_end_to_end(tmp_path):
    r = R.rehearse(tmp_path)
    assert r.stopped_at is None, R.render(r)
    assert [(z["action"], z["units"], z["binding"]) for z in r.sized] == [
        ("OPEN", 948, "risk"), ("ADD", 180, "idea_notional"), ("OPEN", 1128, "idea_notional")]
    shape = [(f["frame"], f.get("action"), f.get("quantity"), f.get("type"), f.get("tif"),
              f.get("role"), f.get("group")) for f in r.frames]
    assert shape == [
        ("PLACE", "BUY", 948, "LMT", "DAY", "ENTRY/EXIT", False),  # A: the entry
        ("PLACE", "SELL", 948, "STP", "GTC", "STP", False),  # its stop, held overnight
        ("AMEND", "SELL", 948, "STP", "GTC", "STP", False),  # the stop raised at the broker
        ("PLACE", "BUY", 180, "LMT", "DAY", "ENTRY/EXIT", False),  # the addition
        ("AMEND", "SELL", 1128, "STP", "GTC", "STP", False),  # the stop sized up
        ("AMEND", "SELL", 564, "STP", "GTC", "STP", False),  # the reduction: the stop down
        ("PLACE", "SELL", 564, "LMT", "DAY", "ENTRY/EXIT", False),  # and the sale
        ("PLACE", "BUY", 1128, "LMT", "DAY", "ENTRY/EXIT", False),  # B, while A is held
        ("PLACE", "SELL", 1128, "STP", "GTC", "STP", True),  # its stop and target, one group
        ("PLACE", "SELL", 1128, "LMT", "GTC", "TGT", True),
        ("AMEND", "SELL", 1128, "STP", "GTC", "STP", True),  # B's stop raised after both
        ("CANCEL", None, None, None, None, None, None),  # B closed: the target first
        ("CANCEL", None, None, None, None, None, None),  # then the stop
        ("PLACE", "SELL", 1128, "LMT", "DAY", "ENTRY/EXIT", False)]  # then the sale
    assert r.journal == {"lines": 23, "header": 1, "contract": 1, "submission": 12, "fill": 6,
                         "start": 3, "submissions_used": 12}
    assert r.count["completed"] == 2 and r.count["target"] == 36
    assert r.count["per_family"] == {"TLT": {"completed": 2, "overlapping": 2, "reduction": 1,
                                             "amendment": 2, "reconnect": 2}}
    assert [x["ended_by"] for x in r.count["ideas"]] == ["stop", "publisher"]
    text = R.render(r)
    assert "RESULT: IT WORKS" in text
    for level in ("88.12", "88.10", "86.40", "86.90", "87.10", "92.00", "1000000", "DU999"):
        assert level not in text  # codes, counts and frames: never a level or an account
