"""paper-test-3 stage 4's four recorded observations (DECIDED 78 and 79) on the fake transport,
through the real SDK: C9 the reconnect evidence, C10a the ONE cancel of the filled entry (each
answer the fake can give), C10b the entry's cancel while its fill is unknown (both orderings of the
fill and the cancel's confirmation, and the fill reported after the confirmation), C11 the send
deadline's slack. No socket is opened. Invented data only.

Timing: every ordering is driven by a hook at a fixed point of the stage (never by a sleep), and a
sign of the slack is asserted only where the test sets the limits so that it cannot depend on the
machine's load."""
# ruff: noqa: F811 - every test requests the stage tests' fixtures tws and p3 by name
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import pytest

pytest.importorskip("ibapi")

from _ibkr_fake_tws_spx import FakeSpxTws, ticker
from test_ibkr_paper_test_3_stages import (  # noqa: F401 - p3 and tws: the stage tests' fixtures
    S4,
    _until_true,
    exits,
    no_working,
    p3,
    position,
    run,
    start4,
    through,
    tws,
)

from tradingbot.ibkr_orders import experiment as X
from tradingbot.ibkr_orders import observations as O
from tradingbot.ibkr_orders import paper_test_3 as P3
from tradingbot.ibkr_orders.counter import SubmissionCounter

D = Decimal
LINES = ("C9", "C10a", "C10b", "C11")


def entry_of(tws) -> int:
    return max(o.order_id for o in tws.orders.values()
               if o.order.action == "BUY" and o.order.parentId == 0 and tws.children(o.order_id))


def cancels(tws, order_id: int) -> int:
    return sum(1 for n, r in tws.requests if n == "CANCEL_ORDER" and r.orderId == order_id)


def _sell_limits_fill(tws):
    """A resting entry (it never fills at the ask by itself); a closing SELL limit fills."""
    real = FakeSpxTws.place

    def place(s, conn, req):
        s.autofill = req.order.orderType == "LMT" and req.order.action == "SELL"
        try:
            real(s, conn, req)
        finally:
            s.autofill = False

    tws.on["PLACE_ORDER"] = place


def _protection_hook(monkeypatch, call: int, after):
    """``after(lifecycle)`` once the ``call``-th protection check has returned (1: after the
    fill, 2: after the hold, 3: C10a's fresh read)."""
    real = P3._Lifecycle.protection
    calls = {"n": 0}

    def protection(self, since, deadline):
        calls["n"] += 1
        got = real(self, since, deadline)
        if calls["n"] == call:
            after(self)
        return got

    monkeypatch.setattr(P3._Lifecycle, "protection", protection)


# --- the evidence and the printed table gain the four lines ------------------------------------------
def test_stages_1_to_3_carry_the_four_lines_as_not_this_stage(tws, p3):
    import json

    from tradingbot.ibkr_orders.config import load_order_config
    through(tws, p3, S4)  # stages 0 to 3, each passed
    cfg = load_order_config(p3)
    for stage in X.PAPER_TEST_3_STAGES[1:4]:
        caps = json.loads(X.evidence_path(cfg, stage).read_text())["capabilities"]
        for k in LINES:
            assert caps[k]["verdict"] == "NOT SHOWN" and caps[k]["proof"] == {"why": "not this stage"}
    assert list(P3.CAPABILITIES) == ["C1", "C2", "C3", "C4", "C5", "C6", "C7", "C8", *LINES,
                                     "FLAGS"]


def test_the_script_prints_the_capability_lines(tws, p3, capsys):
    import importlib.util
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("ibkr_paper_experiment_p3d",
                                                  root / "scripts" / "ibkr_paper_experiment.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    start4(tws, p3)
    mod.build_check = lambda config: (None, "build: OK (test)")
    assert mod.main([S4, "--config", str(p3)]) == 0
    out = capsys.readouterr().out
    line = next(x for x in out.splitlines() if x.startswith("capabilities: "))
    for k in ("C5", "C6", "C7", "C8", *LINES):
        assert f"{k} " in line
    assert "C10a EXITS_UNCHANGED" in line and "C9 SHOWN" in line
    assert "C10b NOT_OBSERVED_IN_PAPER" in line and "C11 " in line


# --- C10a: ONE cancel of the filled entry ------------------------------------------------------------
def test_c10a_refused_by_default_exits_unchanged_and_the_stage_passes(tws, p3):
    """The tws's DEFAULT answer (an assumption: what TWS answers is unknown) refuses the cancel of
    a filled order with 161 and touches nothing: recorded, the stage goes on and passes."""
    start4(tws, p3)
    ev = run(S4, p3)
    assert ev["passed"] and ev["result"] == "STAGE4_PASSED", (ev.get("result"), ev.get("why_failed"))
    rec = ev["c10a_parent_cancel"]
    entry = entry_of(tws)
    assert rec["order_id"] == entry and rec["sent"] and rec["entry_status_before"] == "Filled"
    assert cancels(tws, entry) == 1  # exactly once
    assert rec["reply"]["kind"] == "REFUSED" and rec["reply"]["code"] == 161
    assert rec["reply"]["errors_received"][0]["text"].startswith("Cancel attempted")
    assert rec["reply"]["ms_after_send"] >= 0 and rec["sent_at"]
    assert rec["outcome"] == "EXITS_UNCHANGED" and rec["changes"] == []
    assert rec["read_after"]["ok"] and rec["read_before"] == "protection_after_hold"
    assert ev["capabilities"]["C10a"]["verdict"] == "EXITS_UNCHANGED"
    assert "reply REFUSED" in ev["capabilities"]["C10a"]["proof"]["summary"]
    # after the hold's read and before the raise: the cancel frame, then the raise's frame
    cancel_at = next(i for i, (n, r) in enumerate(tws.requests)
                     if n == "CANCEL_ORDER" and r.orderId == entry)
    amend_at = next(i for i, (n, r) in enumerate(tws.requests)
                    if n == "PLACE_ORDER" and i > cancel_at)
    stop, _ = exits(tws)
    assert tws.requests[amend_at][1].orderId == stop.order_id  # the raise, under the stop's id
    whats = [x["what"] for x in ev["timeline"]]
    assert whats.index("cancel of the filled entry sent (C10a)") < \
        whats.index("raise amendment sent")
    # a cancel is not a submission: 1 + 3 + a pass's 5, as before; the journal holds no cancel
    assert ev["submissions_after"] == 9
    stop, target = exits(tws)
    assert stop.status == "Filled" and target.status == "Cancelled" and position(tws) == 0


def test_c10a_no_reply_is_the_timeout_never_retried(tws, p3):
    start4(tws, p3, filled_entry_cancel="silent")
    ev = run(S4, p3)
    assert ev["passed"], (ev.get("result"), ev.get("why_failed"))
    rec = ev["c10a_parent_cancel"]
    assert rec["reply"]["kind"] == "NO_REPLY"
    assert rec["reply"]["timeout_ms_after_send"] >= rec["wait_seconds"] * 1000
    assert rec["outcome"] == "EXITS_UNCHANGED" and cancels(tws, entry_of(tws)) == 1


@pytest.mark.parametrize("mode", ["cancel_stop", "cancel_children"])
def test_c10a_the_broker_touches_the_exits_the_existing_recovery_closes(tws, p3, mode):
    """TWS cancels one exit, or both, with the filled entry: the share is held and the protection
    is not confirmed exactly as before: the runner's existing recovery (``unprotected``, the
    fallback close) runs unchanged, and the stage is not passed."""
    start4(tws, p3, filled_entry_cancel=mode)
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_PROTECTION_LOST_AT_PARENT_CANCEL" and not ev["passed"], \
        ev.get("why_failed")
    rec = ev["c10a_parent_cancel"]
    stop, target = exits(tws)
    assert rec["outcome"] == "PROTECTION_NOT_CONFIRMED"
    assert any(f"exit {stop.order_id}" in c for c in rec["changes"])
    assert any(f"exit {target.order_id}" in c for c in rec["changes"]) == (
        mode == "cancel_children")
    assert rec["reply"]["kind"] == "REFUSED"  # the entry's own answer: 161
    kids = {c["order_id"] for c in rec["callbacks_after_send"] if c["status"] == "Cancelled"}
    assert stop.order_id in kids
    assert ev["fallback"]["why"] == "STAGE4_PROTECTION_LOST_AT_PARENT_CANCEL"
    assert ev["closed_on_attempt"] == 1 and position(tws) == 0 and no_working(tws)
    assert ev["amendments"] == []  # no raise after it
    assert ev["capabilities"]["C10a"]["verdict"] == "PROTECTION_NOT_CONFIRMED"
    assert ev["capabilities"]["C5"]["verdict"] == "NOT SHOWN"
    assert ev["submissions_after"] == 4 + 3 + 1  # the bracket and the closing limit only


def test_c10a_an_exit_changed_but_still_working_is_not_exactly_as_before(tws, p3):
    """TWS answers the cancel and releases nothing, but the stop exit's status changes (it stays
    working): not exactly as before, so the protection is not confirmed: the recovery."""
    start4(tws, p3)
    real = FakeSpxTws.cancel

    def cancel(s, conn, req):
        real(s, conn, req)
        if req.orderId == entry_of(s):
            stop, _ = exits(s)
            s.release_on_condition = False  # nothing fires from here on
            s._set(stop, "Submitted")
            conn.push(s._status(stop))

    tws.on["CANCEL_ORDER"] = cancel
    ev = run(S4, p3)
    rec = ev["c10a_parent_cancel"]
    assert rec["read_after"]["ok"]  # still working, quantity 1, linked, echoed: but changed
    stop, _ = exits(tws)
    row = rec["read_after"]["exits"][str(stop.order_id)]["row"]
    assert row["status"] == "Submitted"
    before = {**row, "status": "PreSubmitted"}
    assert rec["changes"] == [f"exit {stop.order_id}: changed from {before} to {row}"]
    assert rec["outcome"] == "PROTECTION_NOT_CONFIRMED"
    assert ev["result"] == "STAGE4_PROTECTION_LOST_AT_PARENT_CANCEL" and not ev["passed"]
    assert position(tws) == 0 and no_working(tws)


def test_c10a_the_reply_after_the_fresh_read_is_recorded_late(tws, p3, monkeypatch):
    start4(tws, p3, filled_entry_cancel="refuse_later")
    real = P3._Lifecycle.amend

    def amend(self, oid, level, label):  # after C10a's fresh read, before the raise: the 161
        if label == "raise":
            tws.release_held()
            assert _until_true(lambda: any(e["event"] == "error" and e["order_id"] == self.entry
                                           for e in self.s.order_events))
        return real(self, oid, level, label)

    monkeypatch.setattr(P3._Lifecycle, "amend", amend)
    ev = run(S4, p3)
    assert ev["passed"], (ev.get("result"), ev.get("why_failed"))
    rec = ev["c10a_parent_cancel"]
    assert rec["reply"]["kind"] == "NO_REPLY" and rec["outcome"] == "EXITS_UNCHANGED"
    assert rec["reply_after_the_read"] is True
    assert any(c["event"] == "error" and c["code"] == 161 and c["order_id"] == rec["order_id"]
               for c in rec["callbacks_after_the_read"])
    assert "a reply came after the fresh read" in ev["capabilities"]["C10a"]["proof"]["summary"]


def test_c10a_an_exit_filling_during_its_wait_is_the_hazard(tws, p3, monkeypatch):
    """No answer to the cancel, and the target sells the share while C10a waits for one: the
    wait ends at the fill, the hazard secures the sibling, the stage ends as a sale."""
    start4(tws, p3, filled_entry_cancel="silent")
    real = FakeSpxTws.cancel

    def cancel(s, conn, req):
        real(s, conn, req)
        if req.orderId == entry_of(s):
            s.set_index(9999.0)  # the target fires

    tws.on["CANCEL_ORDER"] = cancel
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_EXIT_FILLED_UNEXPECTEDLY", (ev["result"], ev.get("why_failed"))
    assert "while the cancel of the filled entry was answered (C10a)" in ev["why_failed"]
    assert ev["c10a_parent_cancel"]["outcome"] == "EXIT_FILLED"
    stop, target = exits(tws)
    assert target.status == "Filled" and stop.status == "Cancelled" and position(tws) == 0


def test_c10a_is_not_sent_once_an_exit_has_reported_a_fill(tws, p3, monkeypatch):
    """An exit sold the share after the hold's read: no cancel of the entry; the raise's look
    runs the hazard exactly as merged (nothing sent)."""
    start4(tws, p3, oca_broker_cancels=False)

    def fire(lc):
        tws.set_index(9999.0)
        assert _until_true(lambda: P3._filled(lc.s, lc.target) > 0)

    _protection_hook(monkeypatch, 2, fire)
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_EXIT_FILLED_UNEXPECTEDLY", ev.get("why_failed")
    rec = ev["c10a_parent_cancel"]
    assert rec["sent"] is False and "the hazard comes first" in rec["not_sent"]
    assert cancels(tws, entry_of(tws)) == 0
    assert ev["capabilities"]["C10a"]["verdict"] == "NOT_SENT"
    assert "before the raise was sent" in ev["why_failed"]


def test_c10a_is_sent_once_per_run(tws, p3, monkeypatch):
    start4(tws, p3)
    real = P3._Lifecycle.parent_cancel

    def twice(self, got, before):
        assert real(self, got, before) is False
        return real(self, got, before)  # a second call sends nothing

    monkeypatch.setattr(P3._Lifecycle, "parent_cancel", twice)
    ev = run(S4, p3)
    assert ev["passed"] and cancels(tws, entry_of(tws)) == 1
    assert ev["c10a_parent_cancel"]["not_sent"] == "it was sent once already"


def test_c10a_not_reached_when_the_protection_fails_first(tws, p3):
    start4(tws, p3)
    real = tws.all_open_orders

    def all_open(s, conn, req):  # after the fill, the lookup shows another level
        if any(o.status == "Filled" for o in s.orders.values()):
            from test_ibkr_paper_test_3_stages import _edit
            s.echo_edit = _edit("level")
        real(s, conn, req)
        s.echo_edit = None

    tws.on["REQ_ALL_OPEN_ORDERS"] = all_open
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_PROTECTION_UNCONFIRMED"
    assert "c10a_parent_cancel" not in ev and cancels(tws, entry_of(tws)) == 0
    assert ev["capabilities"]["C10a"]["verdict"] == "NOT_REACHED"


# --- C10b: the entry's cancel while its fill is unknown ---------------------------------------------
def test_c10b_today_the_cancel_is_confirmed_and_no_fill_not_observed(tws, p3):
    through(tws, p3, S4)
    ticker(tws)  # no autofill: the entry rests
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_ENTRY_NOT_FILLED" and not ev["passed"], ev.get("why_failed")
    rec = ev["c10b_entry_cancel"]
    entry = entry_of(tws)
    assert rec["path"] == "STAGE4_ENTRY_NOT_FILLED" and rec["result"] == O.NOT_OBSERVED_IN_PAPER
    assert rec["ordering"] == O.CANCELLED_UNFILLED and rec["fill_reported_at"] is None
    assert rec["cancel_sent_at"] and rec["cancel_sent_ms_after_decision"] >= 0
    seen = [(c["order_id"], c["event"], c.get("code") or c.get("status")) for c in rec["callbacks"]]
    assert (entry, "error", 202) in seen and (entry, "orderStatus", "Cancelled") in seen
    assert [c["ms_after"] for c in rec["callbacks"]] == sorted(c["ms_after"]
                                                               for c in rec["callbacks"])
    reads = rec["reads_after"]
    assert reads["position"] == "0" and reads["entry_executions"] == []
    assert all(v["completed_status"] == "Cancelled" for v in reads["orders"].values())
    assert rec["then"].startswith("ended: STAGE4_ENTRY_NOT_FILLED")
    assert rec["partial_fill"].startswith("cannot occur: one share")
    line = ev["capabilities"]["C10b"]
    assert line["verdict"] == O.NOT_OBSERVED_IN_PAPER
    assert "not observed in paper" in line["proof"]["summary"]
    assert no_working(tws) and position(tws) == 0


def test_c10b_the_fill_wins_the_share_is_held_with_both_exits_confirmed(tws, p3):
    """The first ordering: the fill's callback after the cancel was sent and before any
    confirmation (TWS fills, then refuses the cancel): the share is held, both exits live and
    confirmed by the protection check; the stage goes on as merged (here to its pass)."""
    through(tws, p3, S4)
    ticker(tws)
    tws.entry_cancel_race = "fill_wins"
    ev = run(S4, p3)
    assert ev["passed"], (ev.get("result"), ev.get("why_failed"))
    rec = ev["c10b_entry_cancel"]
    entry = entry_of(tws)
    assert rec["result"] == O.OBSERVED and rec["ordering"] == O.FILL_BEFORE_CANCEL_CONFIRMATION
    assert rec["cancel_confirmed_at"] is None and rec["fill_reported_at"]
    kinds = [(c["order_id"], c["event"]) for c in rec["callbacks"]]
    assert kinds.index((entry, "execDetails")) < kinds.index((entry, "error"))
    assert rec["reads_after"]["position"] == "1" and len(rec["reads_after"]["entry_executions"]) == 1
    stop, _ = exits(tws)
    assert rec["reads_after"]["orders"][str(stop.order_id)]["in_open_orders"] is True
    assert "a held share" in rec["then"]
    assert ev["protection_after_fill"]["ok"]  # both children live and confirmed
    assert ev["capabilities"]["C10b"]["verdict"] == O.OBSERVED
    assert cancels(tws, entry) == 2  # the timeout path's cancel, then C10a's one
    assert ev["c10a_parent_cancel"]["outcome"] == "EXITS_UNCHANGED"


def test_c10b_cancel_confirmed_then_fill_goes_to_the_existing_recovery(tws, p3):
    """The second ordering: the cancel's confirmation first (TWS cancels the exits with it),
    then a fill: the share the runner believed cancelled is held without protection; it is
    handled as any fill reported meanwhile: the protection check fails, the fallback closes."""
    through(tws, p3, S4)
    ticker(tws)
    _sell_limits_fill(tws)
    tws.entry_cancel_race = "cancel_then_fill"
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_PROTECTION_UNCONFIRMED" and not ev["passed"], \
        ev.get("why_failed")
    rec = ev["c10b_entry_cancel"]
    assert rec["result"] == O.OBSERVED and rec["ordering"] == O.CANCEL_CONFIRMED_THEN_FILL
    assert rec["cancel_confirmed_at"] <= rec["fill_reported_at"]
    assert "a held share" in rec["then"]
    assert ev["closed_on_attempt"] == 1 and position(tws) == 0 and no_working(tws)


@pytest.mark.parametrize("when", ["during the confirming reads", "after the confirming reads",
                                  "in the fresh read"])
def test_c10b_a_fill_reported_after_the_cancels_confirmation_is_a_held_share(tws, p3, monkeypatch,
                                                                              when):
    """THE FINDING (merged code): a fill of the entry reported after its cancel was confirmed
    ended the stage as a halt with an unprotected share (fill during the confirming reads) or as
    STAGE4_ENTRY_NOT_FILLED "cancelled (confirmed by a read)" with the share held (after them).
    Now it is a held share, handled as any fill reported meanwhile: the existing recovery closes
    it."""
    through(tws, p3, S4)
    ticker(tws)
    _sell_limits_fill(tws)
    tws.entry_cancel_race = "cancel_then_fill_later"
    real_confirmed, real_lookups = P3._cancelled_confirmed, P3._lookups
    state = {"confirmed": False}

    def release(s, wait=True):
        entry = entry_of(tws)
        tws.release_held()
        if wait:
            assert _until_true(lambda: P3._filled(s, entry) > 0)

    def confirmed(s, oids):
        if when == "during the confirming reads" and tws.held:
            release(s)
        out = real_confirmed(s, oids)
        state["confirmed"] = True
        if when == "after the confirming reads" and tws.held:
            release(s)
        return out

    def lookups(s):
        if when == "in the fresh read" and state["confirmed"] and tws.held:
            release(s, wait=False)  # the read itself delivers it (one inbox, in order)
        return real_lookups(s)

    monkeypatch.setattr(P3, "_cancelled_confirmed", confirmed)
    monkeypatch.setattr(P3, "_lookups", lookups)
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_PROTECTION_UNCONFIRMED" and not ev["passed"], \
        (ev["result"], ev.get("why_failed"))
    rec = ev["c10b_entry_cancel"]
    assert rec["ordering"] == O.CANCEL_CONFIRMED_THEN_FILL and rec["result"] == O.OBSERVED
    assert "after its cancel was confirmed" in rec["then"]
    assert ev["closed_on_attempt"] == 1 and position(tws) == 0 and no_working(tws)


def test_c10b_a_fill_reported_after_the_stages_last_read_is_caught_by_c9(tws, p3, monkeypatch):
    """The residual the runner cannot close: the fill reported after the stage's own last read.
    The stage ends reading flat; C9's reconnect read then shows the share and says so."""
    through(tws, p3, S4)
    ticker(tws)
    tws.entry_cancel_race = "cancel_then_fill_later"
    real_state = P3._position_state

    def state(s):
        out = real_state(s)
        if tws.held:
            entry = entry_of(tws)
            tws.release_held()
            assert _until_true(lambda: P3._filled(s, entry) > 0)
        return out

    monkeypatch.setattr(P3, "_position_state", state)
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_ENTRY_NOT_FILLED"
    c9 = ev["c9_reconnect"]
    assert c9["result"] == "NOT_FLAT_AT_RECONNECT" and "look at the TWS window now" in c9["why"]
    assert c9["state_at_reconnect"]["held"] == "1"
    assert ev["capabilities"]["C9"]["verdict"] == "NOT_FLAT_AT_RECONNECT"
    assert "C9" in ev["why_failed"] and "TWS window" in ev["why_failed"]
    assert position(tws) == 1


def test_c10b_not_observed_when_the_entry_fills_in_time(tws, p3):
    start4(tws, p3)
    ev = run(S4, p3)
    assert ev["passed"] and "c10b_entry_cancel" not in ev
    line = ev["capabilities"]["C10b"]
    assert line["verdict"] == O.NOT_OBSERVED_IN_PAPER
    assert "filled within its timeout" in line["proof"]["why"]


# --- C9: the reconnect evidence --------------------------------------------------------------------
def test_c9_after_a_flat_pass_reconnects_and_reads_everything_whole(tws, p3):
    start4(tws, p3)
    ev = run(S4, p3)
    assert ev["passed"]
    c9 = ev["c9_reconnect"]
    assert c9["result"] == "SHOWN", c9
    stop, target = exits(tws)
    assert c9["sibling"] == {"order_id": target.order_id,
                             "listed_cancelled_with_its_reference": True}
    assert set(c9["orders"]) == {str(entry_of(tws)), str(stop.order_id), str(target.order_id)}
    t = c9["orders"][str(target.order_id)]
    assert t["order_ref"] == t["order_ref_sent"] and t["status"] == "Cancelled"
    assert t["experiment_prefix"] is True and t["completed_time"]
    assert all(o["echo_differences"] == [] for o in c9["orders"].values())
    assert "conditionsCancelOrder" in c9["orders"][str(stop.order_id)]["echo_present_fields"]
    assert len(c9["executions"]) == 2 and all(x["listed"] and not x["differences"]
                                               for x in c9["executions"].values())
    assert c9["order_frames_sent"] == 0 and c9["client_id"] == 7
    assert c9["listed_whole"] and c9["echoes_whole"] and c9["executions_whole"]
    # reads only, on a new connection with the same client id
    starts = [r for n, r in tws.requests if n == "START_API"]
    assert starts[-1].clientId == starts[-2].clientId
    last_start = max(i for i, (n, _) in enumerate(tws.requests) if n == "START_API")
    assert not [n for n, _ in tws.requests[last_start:] if n in ("PLACE_ORDER", "CANCEL_ORDER")]
    assert ev["capabilities"]["C9"]["verdict"] == "SHOWN"
    import json
    assert "DU9990001" not in json.dumps(c9)  # never an account id


def test_c9_does_not_run_while_a_share_is_held(tws, p3):
    start4(tws, p3, release_on_condition=False)
    real_place = FakeSpxTws.place

    def place(s, conn, req):  # closing limits rest unfilled: the share stays held
        if req.order.orderType == "LMT" and req.order.action == "SELL":
            s.autofill = False
        real_place(s, conn, req)
        s.autofill = True

    tws.on["PLACE_ORDER"] = place
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_CLOSE_NOT_FILLED" and position(tws) == 1
    c9 = ev["c9_reconnect"]
    assert c9["result"] == "NOT_RUN" and "did not end flat" in c9["why"]
    starts = [n for n, _ in tws.requests].count("START_API")
    assert starts == 5  # stages 0 to 4 only: no reconnect
    assert ev["capabilities"]["C9"]["verdict"] == "NOT_RUN"


def _after_reconnect(tws) -> bool:
    return [n for n, _ in tws.requests].count("START_API") >= 6  # stages 0-4, then C9's


@pytest.mark.parametrize("gap", ["sibling not listed", "conditions not echoed",
                                 "an execution missing", "an execution changed"])
def test_c9_not_whole_says_what_did_not_come_back(tws, p3, gap):
    start4(tws, p3)
    real_done, real_execs = tws.on["REQ_COMPLETED_ORDERS"], tws.on["REQ_EXECUTIONS"]

    def done(s, conn, req):
        if not _after_reconnect(s):
            return real_done(s, conn, req)
        saved = dict(s.orders)
        _, target = exits(s)
        if gap == "sibling not listed":
            s.orders.pop(target.order_id)
        if gap == "conditions not echoed":
            from test_ibkr_paper_test_3_stages import _edit
            s.echo_edit = _edit("missing")
        try:
            real_done(s, conn, req)
        finally:
            s.orders, s.echo_edit = saved, None

    def execs(s, conn, req):
        if not _after_reconnect(s) or gap not in ("an execution missing",
                                                  "an execution changed"):
            return real_execs(s, conn, req)
        saved = list(s.execs)
        if gap == "an execution missing":  # stage 4's buy and sale both (the reads still agree)
            s.execs = saved[:-2]
        else:  # the sale's price differs
            from ibapi.protobuf.Execution_pb2 import Execution
            contract, ex = saved[-1]
            changed = Execution()
            changed.CopyFrom(ex)
            changed.price = ex.price + 0.01
            s.execs = [*saved[:-1], (contract, changed)]
        try:
            return real_execs(s, conn, req)
        finally:
            s.execs = saved

    tws.on["REQ_COMPLETED_ORDERS"], tws.on["REQ_EXECUTIONS"] = done, execs
    ev = run(S4, p3)
    assert ev["passed"]  # C9 never changes the stage's result
    c9 = ev["c9_reconnect"]
    assert c9["result"] == "NOT_WHOLE"
    want = {"sibling not listed": "the sibling exit listed Cancelled with its reference",
            "conditions not echoed": "every echo whole",
            "an execution missing": "every execution whole",
            "an execution changed": "every execution whole"}[gap]
    assert want in c9["why"]
    if gap == "an execution changed":
        assert [x["differences"] for x in c9["executions"].values() if x["differences"]] == [
            ["price"]]
    if gap == "conditions not echoed":
        stop, _ = exits(tws)
        assert any(d.startswith("conditions: sent 1, echoed 0")
                   for d in c9["orders"][str(stop.order_id)]["echo_differences"])
    assert ev["capabilities"]["C9"]["verdict"] == "NOT_WHOLE"


def test_c9_a_failed_reconnect_is_recorded_not_raised(tws, p3, monkeypatch):
    start4(tws, p3)
    real = P3._reconnect

    def refuse(cfg, ev, first, rec):
        tws.refuse = True  # the reconnect's connection is refused
        try:
            return real(cfg, ev, first, rec)
        finally:
            tws.refuse = False

    monkeypatch.setattr(P3, "_reconnect", refuse)
    ev = run(S4, p3)
    assert ev["passed"] and ev["c9_reconnect"]["result"] == "READ_FAILED"
    assert ev["capabilities"]["C9"]["verdict"] == "READ_FAILED"


def test_c9_is_not_run_after_nothing_was_sent(tws, p3):
    through(tws, p3, S4)
    tws.spy_market_data_type = 3
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_NO_USABLE_QUOTE"
    assert {k: ev["capabilities"][k]["verdict"] for k in LINES} == {
        "C9": "NOT_RUN", "C10a": "NOT_REACHED", "C10b": O.NOT_OBSERVED_IN_PAPER,
        "C11": O.NO_FRAME}
    assert [n for n, _ in tws.requests].count("START_API") == 5


# --- C11: the send deadline's slack -------------------------------------------------------------
def test_c11_the_reads_the_deadline_and_the_frames_on_one_clock(tws, p3):
    start4(tws, p3)
    ev = run(S4, p3)
    assert ev["passed"]
    c11 = ev["c11_deadline_slack"]
    assert [r["read"] for r in c11["reads"]] == ["SPX contract lookup", "SPX quote stream opened",
                                                 "SPY quote", "SPX last"]
    starts = [datetime.fromisoformat(r["started_at"]) for r in c11["reads"]]
    assert starts == sorted(starts) and all(r["took_ms"] >= 0 for r in c11["reads"])
    spy = c11["reads"][2]
    assert spy["usable"] and spy["bid_price_at"] and spy["ask_price_at"] and spy["older_side_at"]
    assert spy["older_side_at"] == min(spy["bid_price_at"], spy["ask_price_at"])
    idx = c11["reads"][3]
    assert idx["usable"] and idx["seen_at"] == min(
        datetime.fromisoformat(idx["last_trade_time"]),
        datetime.fromisoformat(idx["observed_at"])).isoformat(timespec="microseconds")
    frames = c11["frames"]
    assert [f["transmit"] for f in frames] == [False, False, True]
    assert [f["order_id"] for f in frames] == sorted(f["order_id"] for f in frames)
    deadline = datetime.fromisoformat(c11["deadline"]["at"])
    tx = c11["transmitting_frame"]
    assert tx is frames[-1] or tx == frames[-1]
    assert c11["slack_ms"] == round((deadline - datetime.fromisoformat(tx["at"]))
                                    .total_seconds() * 1000, 3)
    assert c11["result"] == (O.FRAME_BEFORE_DEADLINE if c11["slack_ms"] >= 0
                             else O.FRAME_AFTER_DEADLINE)
    assert c11["frame_to_fill_ms"] is not None and c11["frame_to_fill_ms"] >= 0
    assert c11["deadline"]["binding"] in (O.INDEX, O.QUOTE)  # the stand-in never binds
    assert c11["rule"]["limits_seconds"] == {"signal": 90.0, "index": 5.0, "quote": 3.0}
    assert "never binds" in c11["rule"]["publication"]
    assert c11["session_reads_before_the_first_frame"]["took_ms"] >= 0
    assert ev["capabilities"]["C11"]["verdict"] == c11["result"]
    assert ev["submissions_after"] == 9  # a measurement: nothing added


def test_c11_a_frame_after_the_deadline_is_recorded_in_those_terms(tws, p3, monkeypatch):
    monkeypatch.setattr(O, "INDEX_AGE_LIMIT_SECONDS", 1e-6)  # the index's own time, nearly
    start4(tws, p3)
    ev = run(S4, p3)
    assert ev["passed"]  # nothing changed: the staged runner sent the frame
    c11 = ev["c11_deadline_slack"]
    assert c11["result"] == O.FRAME_AFTER_DEADLINE and c11["slack_ms"] < 0
    assert c11["why"].startswith("the runtime's deadline would have prevented this frame, by ")
    assert ev["capabilities"]["C11"]["verdict"] == O.FRAME_AFTER_DEADLINE


def test_c11_a_frame_before_the_deadline(tws, p3, monkeypatch):
    for name in ("INDEX_AGE_LIMIT_SECONDS", "QUOTE_AGE_LIMIT_SECONDS"):
        monkeypatch.setattr(O, name, 3600.0)
    start4(tws, p3)
    ev = run(S4, p3)
    c11 = ev["c11_deadline_slack"]
    assert c11["result"] == O.FRAME_BEFORE_DEADLINE and c11["slack_ms"] > 0
    assert c11["deadline"]["binding"] == O.PUBLICATION  # 90 s < 3600 s: the stand-in binds now


def test_c11_no_frame_when_the_guard_refuses_the_bracket(tws, p3):
    through(tws, p3, S4)
    tws.bid, tws.ask = 2000.00, 2000.02  # above the order value cap: refused, nothing sent
    ticker(tws)
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_ENTRY_REFUSED"
    c11 = ev["c11_deadline_slack"]
    assert c11["result"] == O.NO_FRAME and c11["frames"] == []
    assert c11["staged_time_rule_stopped_the_frame"] is False
    assert "NOTIONAL_CAP" in c11["why"]


def test_the_four_lines_never_add_a_submission_or_a_journal_line(tws, p3):
    start4(tws, p3)
    ev = run(S4, p3)
    from tradingbot.ibkr_orders.config import load_order_config
    cfg = load_order_config(p3)
    c = SubmissionCounter(cfg.state_dir, cfg.experiment, cfg.connection.masked_account())
    c.open()
    try:
        kinds = [e["kind"] for e in c.entries]
    finally:
        c.close()
    assert len(kinds) == ev["submissions_after"] == 9 and "CANCEL" not in kinds
