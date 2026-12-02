"""The offline runtime-to-paper REHEARSAL (tests/r2p_rehearsal.py) as a test: one invented S&P 500
opening from the replay source, through the runtime's own assembly in mode "paper", the shipped
interpreter, the gateway under the approved setup (the committed paper mapping), the execution core
and the paper broker binding, arrives at a FAKE SDK session as the SPY entry and its two
index-fired exits, and the core confirms the protection from the broker's echo. No socket, no private file, no
real post. Requires the real ``ibapi``."""
from __future__ import annotations

import pytest

pytest.importorskip("ibapi")

import r2p_rehearsal as R
from _ibkr_fake_tws_spx import SPX_CON_ID, SPY_CON_ID


def test_one_invented_instruction_reaches_the_fake_session_as_the_entry_and_its_index_exits(
        tmp_path):
    r = R.rehearse(tmp_path)
    assert r.stopped_at is None, R.render(r)
    (d,) = r.decisions
    assert d["action"] == "OPEN"
    for reason in ("PAPER_OPEN", "MAPPING_REFERENCE_TRIGGER", "REFERENCE_AS_COLLAR",
                   "ENTRY_ANCHOR_REFERENCE_LAST", "STOP_DISTANCE_FROM_LIVE_REFERENCE",
                   "BROKER_FILLED", "PROTECTION_CONFIRMED"):
        assert reason in d["reasons"], R.render(r)
    ref = d["order_ref"]
    entry, stop, target = r.frames
    spy = f"SPY STK conId {SPY_CON_ID}"
    assert (entry["contract"], entry["action"], entry["quantity"], entry["type"], entry["limit"],
            entry["tif"], entry["transmit"], entry["order_ref"], entry["conditions"],
            entry["oca_group"]) == (spy, "BUY", "1", "LMT", 680.12, "DAY", False,
                                    f"{R.EXPERIMENT}:{ref}", [], None)
    for frame, suffix, is_more, level, transmit in ((stop, "STP", False, 6650.0, False),
                                                    (target, "TGT", True, 6950.0, True)):
        assert (frame["contract"], frame["action"], frame["quantity"], frame["type"],
                frame["limit"], frame["tif"], frame["parent_id"], frame["transmit"],
                frame["order_ref"]) == (spy, "SELL", "1", "MKT", None, "DAY",
                                        entry["order_id"], transmit,
                                        f"{R.EXPERIMENT}:{ref}.{suffix}")
        assert (frame["oca_group"], frame["oca_type"]) == (f"{R.EXPERIMENT}:{ref}.OCA", 1)
        assert frame["conditions"] == [{"type": 1, "index_con_id": SPX_CON_ID,
                                        "exchange": "CBOE", "is_more": is_more, "level": level,
                                        "trigger_method": 2}]
        assert frame["conditions_cancel_order"] is False
        assert frame["conditions_ignore_rth"] is False
    # each exit valued at the live bid by the guard and again by its re-check before the frame
    assert [t for s, t in r.stages if s == "guard: value of the MKT exit"] == [
        f"order {f['order_id']} valued at the live bid 680.1: ALLOW"
        for f in (stop, target, stop, target)]
    # every order was journaled before its frame, under the experiment's own cap
    assert r.session["submissions_used"] == 3 and r.session["order_frames_sent"] == 3
    assert r.session["journal"] == [f"PARENT BUY {R.EXPERIMENT}:{ref}",
                                    f"CHILD SELL {R.EXPERIMENT}:{ref}.STP",
                                    f"CHILD SELL {R.EXPERIMENT}:{ref}.TGT"]
    # protection confirmed from the broker's own echo: both exits handed to the core with their
    # condition, the core's ledger protection CONFIRMED, no unprotected report
    assert [o["condition"] for o in r.core_view] == ["BELOW 6650", "ABOVE 6950"]
    assert r.protection == ["CONFIRMED"]
    # correction round 1: ONE index read for the decision's reference time (the cycle's
    # reconciliation is answered from it), and the session's inputs recorded at start
    index = [t for s, t in r.stages if s == "broker binding: index read"]
    assert sum("REUSED" in t for t in index) == 1 and "age at its observation" in index[0]
    assert any(s == "runtime: session inputs (SHA-256)" for s, _ in r.stages)
    assert not any(e["event"] == "UNPROTECTED_POSITION" for e in r.journal)
