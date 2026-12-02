"""The session's WORKING state and protection (correction round 1, the independent review's section
3, item 6 of 10 (c)), offline, on the FAKE SDK session (``tests/r2p_harness.py``). Requires the real
``ibapi``. No socket, no private file, invented data only.

Verified in the adapter: ``PaperOrderSession`` counts an Inactive order as working (open: at IBKR
an inactive order may be held and become active again) and a PendingCancel one too, which is right
for netting and for what may still fire, and wrong for protection. Protection is decided in the
binding's echo rule (``echo_problems``, ``_order``): an index exit, or its pair's other exit, counts
only while PreSubmitted or Submitted; Inactive or PendingCancel at the broker: the share is reported
unprotected, nothing is sent because of it, and confirmation returns with the state.
"""
from __future__ import annotations

import pytest

pytest.importorskip("ibapi")

from r2p_harness import PaperRun
from test_r2p_end_to_end import opened
from test_r2p_sibling import cancels


@pytest.mark.parametrize("status", ["Inactive", "PendingCancel"])
@pytest.mark.parametrize("which", ["stop", "target"])
def test_an_inactive_or_pending_cancel_exit_is_not_protection(tmp_path, status, which):
    with PaperRun(tmp_path) as run:
        opened(run)
        stop, target = (f["order_id"] for f in run.frames()[1:])
        oid = stop if which == "stop" else target
        assert run.protection() == ["CONFIRMED"]
        assert run.session.sent_and_echo(oid)[2] is True  # the session's own "working"
        run.tws.set_status(oid, status)
        run.cycles(2)
        assert run.session.sent_and_echo(oid)[2] is True  # still open for the session ...
        assert run.protection() == ["UNPROTECTED"]  # ... but not protection
        assert "UNPROTECTED_POSITION" in run.open_exceptions()
        assert f"order {oid}: not working" in run.broker.echo_problems(stop)
        assert len(run.frames()) == 3 and cancels(run) == []  # nothing sent because of it
        run.tws.set_status(oid, "PreSubmitted")
        run.cycles(2)
        assert run.protection() == ["CONFIRMED"]
