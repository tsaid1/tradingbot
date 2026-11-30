"""[interpreter] follow_confirmed_positions, R5: a past-tense report of an exit (a fresh announcement, a
stop-triggered report, a recap) never sends an order for a bot-held lot of an idea the publisher stated
closed; the operator is told once (EXIT_REPORTED_POSITION_STILL_HELD) and the lot's stop and target stay
as they are. Later CURRENT closes and stop changes still reach the lot through every gateway check.

Invented text and prices only (sentences reused from the existing tests); every service test runs the
real mock path through tests/confirmed_position_harness.py.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from confirmed_position_harness import OPENERS, run_sequence
from test_confirmed_positions import (
    ADD,
    CLOSE,
    FUT_LOT,
    HALTED_CLOSE,
    HELD,
    LONG2,
    MULTI,
    QOIL_CLOSE,
    RAISE,
    REOPEN,
    T0,
    _context,
    _interp,
    _reasons,
    _reopened_context,
    _sp,
    _statuses,
)

from tradingbot.event_models import Timing
from tradingbot.models import Action, PositionSide
from tradingbot.tkl_interpreter import ConfirmedIdea, IdeaView, MessageClass, TklInterpreter

KIND = "EXIT_REPORTED_POSITION_STILL_HELD"
ANNOUNCED = "$TLT: We closed our long at $88.50."                 # a fresh past-tense announcement
STOPPED = "We were stopped out of our $TLT long at $86.00."       # a stop-triggered report
RECAP = "Yesterday we closed our $TLT long at $88.50."            # a recap
REPORTS = {"announcement": ANNOUNCED, "stop_triggered": STOPPED, "recap": RECAP}
KEY = f"EXIT_REPORTED_HELD:{HELD}"


def _open(step: dict, kind: str = KIND) -> list[str]:
    return [a for a in step["alerts"] if f" {kind} " in a]


def _kinds(step: dict, kind: str = KIND) -> int:
    return step["notified"].count(kind)


# ----------------------------------------------------------------------------- interpreter level

@pytest.mark.parametrize("kind", REPORTS)
def test_r5_r1_a_report_reads_exactly_as_without_the_switch(kind):
    """R1's situation (no open idea, the bot holds the stated-closed lot): the report stays
    RETROSPECTIVE and carries no idea, exactly the reading and action of the switch off."""
    text = REPORTS[kind]
    interp, calls = _interp(_context(), LONG2)
    out = interp.interpret(_sp(text, 10))
    c, a = out.classifications[0], out.parsed.actions[0]
    assert c.message_class == MessageClass.RETROSPECTIVE and c.underlying == Action.CLOSE
    assert a.timing == Timing.HISTORICAL and a.idea_reference is None
    assert not a.reason.endswith("/confirmed_position")
    assert out == TklInterpreter(context=_context()).interpret(_sp(text, 10))
    assert calls == [1]


@pytest.mark.parametrize("kind", REPORTS)
def test_r5_r4_a_report_reconciles_the_publisher_idea_and_never_acts_on_the_lot(kind):
    interp, _ = _interp(_reopened_context(), LONG2)
    out = interp.interpret(_sp(REPORTS[kind], 10))
    c, a = out.classifications[0], out.parsed.actions[0]
    assert c.message_class == MessageClass.RETROSPECTIVE and c.idea_reference == "x:a1"   # P
    assert a.timing == Timing.HISTORICAL and a.idea_reference == "x:a1"                  # never o:a1
    assert not a.reason.endswith("/confirmed_position")


def test_r5_r4_two_lots_a_report_still_reconciles():
    ctx = _reopened_context()
    ctx.ideas["q:a1"] = IdeaView(idea_id="q:a1", source_id="q", asset="TLT", side=PositionSide.LONG,
                                 opened_at=T0 + timedelta(minutes=1), closed_at=T0 + timedelta(minutes=6))
    held = {**LONG2, "q:a1": ConfirmedIdea(side=PositionSide.LONG, quantity=2, status="OPEN", single_contract=True)}
    interp, _ = _interp(ctx, held)
    out = interp.interpret(_sp(ANNOUNCED, 10))
    assert out.classifications[0].message_class == MessageClass.RETROSPECTIVE
    assert out.parsed.actions[0].timing == Timing.HISTORICAL


def test_r5_main_announcement_of_an_open_idea_is_unchanged():
    """A fresh announcement of an idea the publisher's book still has open stays main's current
    reduce-only close of that idea, with the switch on as off (also when R4 does not apply because
    the old lot is in a month-selected family, or because the bot holds the publisher's idea)."""
    cases = [
        (_context(closed_minutes=None), LONG2, "o:a1"),                     # the bot holds the open idea
        (_reopened_context(), FUT_LOT, "x:a1"),                            # R4 off: not single-contract
        (_reopened_context(), {**LONG2, "x:a1": ConfirmedIdea(side=PositionSide.LONG, quantity=2,
                                                              status="OPEN")}, "x:a1"),
    ]
    for ctx_on, held, idea in cases:
        ctx_off = _context(closed_minutes=None) if idea == "o:a1" else _reopened_context()
        on, _ = _interp(ctx_on, held)
        out = on.interpret(_sp(ANNOUNCED, 10))
        assert out.classifications[0].message_class == MessageClass.EXIT_ANNOUNCEMENT
        assert out.parsed.actions[0].timing == Timing.CURRENT and out.parsed.actions[0].idea_reference == idea
        assert out == TklInterpreter(context=ctx_off).interpret(_sp(ANNOUNCED, 10))


def test_r5_reported_held_lots():
    interp, _ = _interp(_context(), LONG2)
    for text in REPORTS.values():
        post = _sp(text, 10)
        assert interp.reported_held_lots(post, interp.interpret(post), LONG2) == [("a1", "o:a1")]
    post = _sp(CLOSE, 10)                                       # a current close: not a report
    assert interp.reported_held_lots(post, interp.interpret(post), LONG2) == []
    flat = {"o:a1": ConfirmedIdea(side=PositionSide.LONG, quantity=0, status="CLOSED")}
    post = _sp(ANNOUNCED, 10)
    assert interp.reported_held_lots(post, interp.interpret(post), flat) == []
    unverified = _sp(ANNOUNCED, 10).model_copy(update={"verified_author": False})
    assert interp.reported_held_lots(unverified, interp.interpret(unverified), LONG2) == []
    off = TklInterpreter(context=_context())
    assert off.reported_held_lots(post, off.interpret(post), LONG2) == []


def test_r5_a_past_tense_partial_exit_is_a_report_too():
    text = "$TLT: Some of the long was trimmed at $92.40."
    interp, _ = _interp(_context(), LONG2)
    post = _sp(text, 10)
    out = interp.interpret(post)
    c, a = out.classifications[0], out.parsed.actions[0]
    assert c.message_class == MessageClass.RETROSPECTIVE and c.underlying == Action.REDUCE
    assert a.timing == Timing.HISTORICAL and a.idea_reference is None
    assert interp.reported_held_lots(post, out, LONG2) == [("a1", "o:a1")]


def test_r5_reported_held_lots_two_lots_both_named():
    ctx = _context()
    ctx.ideas["q:a1"] = IdeaView(idea_id="q:a1", source_id="q", asset="TLT", side=PositionSide.LONG,
                                 opened_at=T0 + timedelta(minutes=1), closed_at=T0 + timedelta(minutes=6))
    held = {**LONG2, "q:a1": ConfirmedIdea(side=PositionSide.LONG, quantity=2, status="OPEN")}
    interp, _ = _interp(ctx, held)
    post = _sp(ANNOUNCED, 10)
    assert interp.reported_held_lots(post, interp.interpret(post), held) == [("a1", "o:a1"), ("a1", "q:a1")]


@pytest.mark.parametrize("kind", ["stop_triggered", "recap"])
def test_r5_point3_a_report_that_closes_an_open_idea_names_it_once_observed(kind):
    interp, _ = _interp(_context(closed_minutes=None), LONG2)
    post = _sp(REPORTS[kind], 10)
    out = interp.interpret(post)
    assert out.classifications[0].message_class == MessageClass.RETROSPECTIVE
    assert interp.reported_held_lots(post, out, LONG2) == []       # the idea is still open
    interp.observe(post, out)                                     # the publisher's book closes it
    assert interp.reported_held_lots(post, out, LONG2) == [("a1", "o:a1")]


# ----------------------------------------------------------------------------- the owner's verifications

@pytest.mark.parametrize("kind", REPORTS)
@pytest.mark.parametrize("situation", ["rule1", "rule4"])
def test_owner_i_report_with_a_valid_quote_sends_zero_orders_and_leaves_stop_and_target(kind, situation):
    setup = [HALTED_CLOSE] + ([REOPEN] if situation == "rule4" else [])
    on = run_sequence([*setup, {"text": REPORTS[kind], "market": "88.50"}], follow=True, alerts=True)
    before, report = on[-2], on[-1]
    assert [s for s in _statuses(report)] == [("CLOSE", "RECONCILE")]
    assert report["orders"] == [] and report["stop_changes"] == []
    assert report["open_orders"] == before["open_orders"]          # same refs, prices, nothing cancelled
    assert report["stops"] == ["TLT SELL 2 STOP 86.00"] and report["working"] == ["TLT child:SELL 2 LMT @95.00 RO"]
    assert report["position"] == ["TLT +2"] and report["ledger"] == [f"{HELD} LONG 2 OPEN stop 86.00"]
    assert report["targets"] == ([] if situation == "rule1" else ["CLOSE->9002:a1"])
    assert report["publisher"] == before["publisher"] or situation == "rule4"
    if situation == "rule4":   # the publisher's book closes its own idea; the lot is untouched
        assert report["publisher"] == [f"{HELD} LONG closed stop 86.00", "9002:a1 LONG closed stop 86.50"]
    assert _open(report) == [f"{KEY} {KIND} n=1"] and _kinds(report) == 1


def test_owner_i_the_alert_text_carries_identifiers_codes_and_numbers_only():
    on = run_sequence([HALTED_CLOSE, ANNOUNCED], follow=True, alerts=True)
    [event] = on[-1]["report_events"]
    assert event == {"idea_id": HELD, "source_id": "9002", "revision": 1, "action_id": "a1", "quantity": 2}
    [message] = on[-1]["notified_text"]
    ref = next(o.split()[0] for o in on[-1]["open_orders"] if " STP " in o)
    assert message.startswith(f"idea {HELD} TLT STK:TLT:")
    assert (f"1 time(s) (first: source 9002 r1 a1); no order was sent for any report. The ledger holds 2 "
            f"now; confirmed stop working: {ref} at 86.00. A current close, reduction or stop change of the "
            "publisher on TLT LONG acts on this lot through the gateway's usual checks; otherwise decide on it at "
            "the broker by hand") in message
    assert "$" not in message and "closed our" not in message            # no post text


def test_owner_ii_repeated_reports_notify_once_resolve_when_flat_and_raise_again():
    k = 3
    posts = [HALTED_CLOSE, *[ANNOUNCED] * k, CLOSE,
             OPENERS["long"], HALTED_CLOSE, STOPPED]
    on = run_sequence(posts, follow=True, alerts=True)
    reports = on[2:2 + k]
    assert sum(_kinds(s) for s in reports) == 1                     # one notification for k reports
    assert all(_open(s) == [f"{KEY} {KIND} n=1"] for s in reports)
    assert [e["source_id"] for e in reports[-1]["report_events"]] == ["9002", "9003", "9004"]   # a row per report
    assert all(s["orders"] == [] for s in reports)
    closed = on[2 + k]
    assert closed["orders"] == ["SELL 2 LMT @87.62 RO"] and closed["position"] == []
    assert _open(closed) == []                                       # resolved: the ledger is flat
    new_key = "EXIT_REPORTED_HELD:9006:a1"   # the second opening
    assert on[-1]["position"] == ["TLT +2"] and _open(on[-1]) == [f"{new_key} {KIND} n=1"]
    assert _kinds(on[-1]) == 1                                       # a new discrepancy notifies again
    assert sum(_kinds(s) for s in on) == 2


def test_owner_ii_no_re_alert_while_open_by_cycle_or_by_a_later_report(tmp_path):
    """With realert_seconds shortened to 1 s, the alert stays open across many cycles and three
    reports a minute apart (each one more than realert_seconds after the notification) and is
    notified exactly once: neither the cycle nor a repeated report re-alerts it."""
    from confirmed_position_harness import START, RecordingNotifier, SequenceRun

    from tradingbot.runtime.service import EXIT_REPORT_ALERT_PREFIX
    texts = [OPENERS["long"], CLOSE, ANNOUNCED, ANNOUNCED, ANNOUNCED]
    run = SequenceRun(tmp_path, texts, follow=True, notifier=RecordingNotifier())
    try:
        run.service.alerter.realert_seconds = 1.0
        run.run_until(30)
        run.config.paths.halt_file.write_text("invented halt\n", encoding="utf-8")
        run.run_until(90)
        run.config.paths.halt_file.unlink()
        run.run_until(300)
        run.clock.advance(3600)
        run.run_until((run.clock.now() - START).total_seconds() + 60)
        alerts = [a for a in run.store.alerts(open_only=True) if a["key"].startswith(EXIT_REPORT_ALERT_PREFIX)]
        assert [(a["key"], a["notified"]) for a in alerts] == [(KEY, 1)]
        assert [k for k, _, _ in run.notifier.sent].count(KIND) == 1
        rows = [e["detail"]["source_id"] for e in run.store.events() if e["event"] == "EXIT_REPORT_RECORDED"]
        assert rows == ["9002", "9003", "9004"]                    # one row per report, none per cycle
        assert "3 time(s)" in alerts[0]["detail"]
    finally:
        run.close()


def test_owner_iii_later_current_instructions_reach_the_lot_and_execute():
    on = run_sequence([HALTED_CLOSE, ANNOUNCED, ANNOUNCED, RAISE, CLOSE], follow=True, alerts=True)
    assert on[4]["targets"] == [f"MODIFY->{HELD}"] and _statuses(on[4]) == [("MODIFY", "EXECUTED")]
    assert on[4]["stop_changes"] == ["STOP 86.00->87.00"] and _open(on[4])     # still held: still open
    assert on[5]["targets"] == [f"CLOSE->{HELD}"] and _statuses(on[5]) == [("CLOSE", "EXECUTED")]
    assert on[5]["orders"] == ["SELL 2 LMT @87.62 RO"] and on[5]["position"] == [] and on[5]["stops"] == []
    assert _open(on[5]) == []


def test_owner_iii_rule4_later_current_instructions_reach_the_lot():
    on = run_sequence([HALTED_CLOSE, REOPEN, STOPPED, RAISE, CLOSE], follow=True, alerts=True)
    assert _statuses(on[3]) == [("CLOSE", "RECONCILE")] and on[3]["orders"] == []
    assert on[4]["targets"] == [f"MODIFY->{HELD}"] and on[4]["stop_changes"] == ["STOP 86.00->87.00"]
    # the publisher's book closed its open idea with the report, so the close is R1's
    assert on[5]["targets"] == [f"CLOSE->{HELD}"] and on[5]["orders"] == ["SELL 2 LMT @87.62 RO"]
    assert on[5]["position"] == [] and _open(on[5]) == []


@pytest.mark.parametrize("later, reasons", [
    ({"text": CLOSE, "stale_quote": 120}, ["QUOTE_STALE_OR_FUTURE"]),
    ({"text": CLOSE, "bid": "87.50", "ask": "90.00"}, ["SPREAD_TOO_WIDE"]),
    ({"text": CLOSE, "halt": True}, None),
    ("$TLT: Lowering our stop to $85.00.", ["STOP_WIDENING_REQUIRES_POLICY_REVIEW"]),
    ("$TLT: Raising our stop to $89.00.", ["STOP_ON_WRONG_SIDE_OF_MARKET"]),
], ids=["stale_quote", "wide_spread", "halt", "widened_stop", "stop_beyond_market"])
def test_owner_iii_the_usual_gateway_checks_still_refuse_them(later, reasons):
    on = run_sequence([HALTED_CLOSE, ANNOUNCED, later], follow=True, alerts=True)
    step = on[-1]
    assert step["targets"] and step["targets"][0].endswith(f"->{HELD}")    # it reached the lot
    assert step["orders"] == [] and step["stop_changes"] == [] and step["position"] == ["TLT +2"]
    assert step["open_orders"] == on[-2]["open_orders"]
    if reasons is None:
        assert _statuses(step) == [("CLOSE", "HALTED")] and "HALT_SWITCH_PRESENT" in _reasons(step)[0]
    else:
        assert _reasons(step) == [reasons]
    assert _open(step) == [f"{KEY} {KIND} n=1"]                       # still held: the alert stays


# ----------------------------------------------------------------------------- more situations

def test_point3_a_stop_triggered_report_of_an_open_idea_raises_the_alert_with_the_switch_on_only():
    on = run_sequence([STOPPED, RAISE], follow=True, alerts=True)
    off = run_sequence([STOPPED, RAISE], follow=None, alerts=True)
    for run in (on, off):   # main: RETROSPECTIVE, reconciles, the book closes the idea, the bot keeps it
        assert _statuses(run[1]) == [("CLOSE", "RECONCILE")] and run[1]["orders"] == []
        assert run[1]["position"] == ["TLT +2"] and run[1]["publisher"] == [f"{HELD} LONG closed stop 86.00"]
    assert _open(on[1]) == [f"{KEY} {KIND} n=1"] and _open(off[1]) == []
    assert on[2]["stop_changes"] == ["STOP 86.00->87.00"]                 # R1, as merged
    assert _reasons(off[2]) == [["SOURCE_AMBIGUITIES", "NO_OPEN_IDEA_IN_CONTEXT"]]


def test_point3_no_alert_when_the_bot_stop_has_filled():
    on = run_sequence([{"text": STOPPED, "market": "85.50"}], follow=True, alerts=True)
    assert on[1]["position"] == [] and _open(on[1]) == [] and _kinds(on[1]) == 0


def test_main_announcement_of_an_open_idea_is_identical_on_and_off():
    for posts in ([ANNOUNCED], [{"text": ANNOUNCED, "bid": "87.50", "ask": "90.00"}]):
        on = run_sequence(posts, follow=True, alerts=True)
        off = run_sequence(posts, follow=None, alerts=True)
        assert on == off and all(_open(s) == [] for s in on)


def test_two_legacy_lots_a_report_alerts_each_lot_and_sends_nothing():
    posts = [HALTED_CLOSE, REOPEN, HALTED_CLOSE, {"text": ANNOUNCED, "restart": True, "follow": True},
             ANNOUNCED, RAISE]
    run = run_sequence(posts, follow=None, alerts=True)
    report = run[4]
    assert report["orders"] == [] and report["open_orders"] == run[3]["open_orders"]
    assert _open(report) == [f"{KEY} {KIND} n=1", f"EXIT_REPORTED_HELD:9002:a1 {KIND} n=1"]
    assert _kinds(report) == 2 and _kinds(run[5]) == 0
    assert _reasons(run[6]) == [["SOURCE_AMBIGUITIES", MULTI]] and run[6]["stop_changes"] == []


def test_short_mirror_report():
    posts = [{"text": "$TLT: Covering our short here.", "halt": True}, "$TLT: Most of the short was covered at $84.20.",
             "$TLT: Covering our short here."]
    on = run_sequence(posts, follow=True, context="short", alerts=True)
    assert on[2]["orders"] == [] and on[2]["stops"] == ["TLT BUY 2 STOP 91.50"]
    assert _open(on[2]) == [f"{KEY} {KIND} n=1"]
    assert on[3]["orders"] == ["BUY 2 LMT @89.38 RO"] and _open(on[3]) == []


def test_month_selected_family_report_sends_nothing_and_r1_still_reaches_the_lot():
    report = "$QOIL: We closed our long at 71.37."
    posts = [{"text": QOIL_CLOSE, "halt": True}, report, "$QOIL: Raising our stop to 70.40.", QOIL_CLOSE]
    on = run_sequence(posts, follow=True, context="long_qoil", alerts=True)
    jul = "FUT:QOF:20260708:-:-:9202"
    assert on[2]["orders"] == [] and on[2]["stops"] == [f"{jul} SELL 2 STOP 69.80"]
    assert _open(on[2]) == [f"{KEY} {KIND} n=1"]
    assert on[3]["stop_changes"] == ["STOP 69.80->70.40"] and on[3]["targets"] == [f"MODIFY->{HELD}"]
    assert on[4]["position"] == [] and _open(on[4]) == []


def test_an_addition_after_a_report_is_still_never_routed_to_the_lot():
    on = run_sequence([HALTED_CLOSE, ANNOUNCED, ADD], follow=True, alerts=True)
    assert on[3]["orders"] == [] and _reasons(on[3]) == [["SOURCE_AMBIGUITIES", "NO_OPEN_IDEA_IN_CONTEXT"]]


@pytest.mark.parametrize("follow", [None, False])
def test_switch_off_no_alert_and_no_journal_row(follow):
    on = run_sequence([HALTED_CLOSE, ANNOUNCED, STOPPED, RECAP], follow=follow, alerts=True)
    assert all(_open(s) == [] and s["report_events"] == [] for s in on)


# ----------------------------------------------------------------------------- review round 2

def _drive(tmp_path, texts, *, halts=(1,), hooks=None, follow=True, notifier=None):
    """Run the opener plus ``texts`` (post i at offset 60*i) on a fresh service; ``hooks[i](run)``
    runs just before post i is processed. Returns the open run (the caller closes it)."""
    from confirmed_position_harness import OFFSET, RecordingNotifier, SequenceRun
    run = SequenceRun(tmp_path, [OPENERS["long"], *texts], follow=follow, notifier=notifier or RecordingNotifier())
    for i in range(len(texts) + 1):
        if hooks and i in hooks:
            hooks[i](run)
        if i in halts:
            run.config.paths.halt_file.write_text("invented halt\n", encoding="utf-8")
        run.run_until(OFFSET * i + OFFSET / 2)
        if i in halts:
            run.config.paths.halt_file.unlink()
    return run


def _rows(run):
    return [e["detail"] for e in run.store.events() if e["event"] == "EXIT_REPORT_RECORDED"]


def _exit_alerts(run):
    return [(a["key"], a["resolved_at"] is None, a["notified"]) for a in run.store.alerts()
            if a["key"].startswith("EXIT_REPORTED_HELD:")]


def _sent(run):
    return [k for k, _, _ in run.notifier.sent].count(KIND)


def _once(target, name):
    """Replace ``target.name`` by a wrapper that raises on its first call only."""
    real, state = getattr(target, name), {"n": 0}

    def wrapper(*a, **k):
        state["n"] += 1
        if state["n"] == 1:
            raise RuntimeError("invented one-shot failure")
        return real(*a, **k)
    setattr(target, name, wrapper)


def _once_after(target, name):
    """The first call goes through, then raises (a failure right after it took effect)."""
    real, state = getattr(target, name), {"n": 0}

    def wrapper(*a, **k):
        out = real(*a, **k)
        state["n"] += 1
        if state["n"] == 1:
            raise RuntimeError("invented failure after the call")
        return out
    setattr(target, name, wrapper)


@pytest.mark.parametrize("where", ["reading_the_lots", "after_the_signal_was_stored", "opening_the_alert"])
def test_f1_a_one_shot_failure_never_loses_the_alert(tmp_path, where):
    def inject(run):
        if where == "reading_the_lots":
            _once(run.service.interpreter, "reported_held_lots")
        elif where == "after_the_signal_was_stored":
            _once_after(run.service.store, "record_signal")
        else:
            _once(run.service.alerter, "raise_")
    run = _drive(tmp_path, [CLOSE, ANNOUNCED], hooks={2: inject})
    try:
        failed = [e for e in run.store.events()
                  if e["event"] in ("POST_PROCESSING_FAILED", "EXIT_REPORT_CHECK_FAILED")]
        assert failed                                              # the failure did happen
        run.run_until(600)
        assert [r["source_id"] for r in _rows(run)] == ["9002"]    # one row, never a second
        assert _exit_alerts(run) == [(KEY, True, 1)] and _sent(run) == 1
        assert [p.quantity for p in run.service.coordinator.ledger()] == [2]
    finally:
        run.close()


class _Crash(BaseException):
    """Escapes every ``except Exception`` of the service: the process dies at that point."""


def test_f1_a_crash_after_the_signal_then_a_restart_still_alerts_once(tmp_path):
    def dies_after_the_report_signal(run):
        real = run.service.store.record_signal

        def dies(*a, **k):
            out = real(*a, **k)
            if k["signal"]["source_id"] == "9002":
                raise _Crash()
            return out
        run.service.store.record_signal = dies

    from confirmed_position_harness import RecordingNotifier, SequenceRun
    run = SequenceRun(tmp_path, [OPENERS["long"], CLOSE, ANNOUNCED], follow=True, notifier=RecordingNotifier())
    try:
        run.run_until(30)
        run.config.paths.halt_file.write_text("invented halt\n", encoding="utf-8")
        run.run_until(90)
        run.config.paths.halt_file.unlink()
        dies_after_the_report_signal(run)
        with pytest.raises(_Crash):
            run.run_until(150)
        assert _exit_alerts(run) == [] and len(_rows(run)) == 1     # recorded, not yet alerted
        run.restart()                                              # a new service on the same files
        run.run_until(700)
        assert _exit_alerts(run) == [(KEY, True, 1)] and len(_rows(run)) == 1 and _sent(run) == 1
    finally:
        run.close()


def test_f3_a_report_recorded_before_a_rollback_opens_no_alert_with_the_switch_off(tmp_path):
    from confirmed_position_harness import RecordingNotifier, SequenceRun
    run = SequenceRun(tmp_path, [OPENERS["long"], CLOSE, ANNOUNCED], follow=True, notifier=RecordingNotifier())
    try:
        run.run_until(30)
        run.config.paths.halt_file.write_text("invented halt\n", encoding="utf-8")
        run.run_until(90)
        run.config.paths.halt_file.unlink()
        real = run.service.store.record_signal

        def dies(*a, **k):
            out = real(*a, **k)
            if k["signal"]["source_id"] == "9002":
                raise _Crash()
            return out
        run.service.store.record_signal = dies
        with pytest.raises(_Crash):
            run.run_until(150)
        run.restart(follow=False)                                  # rolled back before any cycle check
        run.run_until(700)
        assert len(_rows(run)) == 1 and _exit_alerts(run) == [] and _sent(run) == 0
    finally:
        run.close()


def test_f1_s1_a_duplicate_delivery_writes_no_row_and_notifies_nothing(tmp_path):
    run = _drive(tmp_path, [CLOSE, ANNOUNCED])
    try:
        before = (_rows(run), _exit_alerts(run), list(run.notifier.sent))
        run.service._handle(run.posts[2])                         # the same post handled again
        run.run_until(300)
        assert (_rows(run), _exit_alerts(run), list(run.notifier.sent)) == before
    finally:
        run.close()


def test_f2_the_alert_text_follows_the_ledger_and_its_refresh_never_notifies(tmp_path):
    run = _drive(tmp_path, [CLOSE, ANNOUNCED, RAISE, "$TLT: Selling half here."])
    try:
        [alert] = [a for a in run.store.alerts(open_only=True) if a["key"] == KEY]
        [lot] = run.service.coordinator.ledger()
        assert lot.quantity == 1 and lot.stop_price == "87.00"
        assert f"The ledger holds 1 now; confirmed stop working: {lot.stop_ref} at 87.00." in alert["detail"]
        assert "holds 2" not in alert["detail"] and "86.00" not in alert["detail"]
        assert alert["notified"] == 1 and _sent(run) == 1
    finally:
        run.close()


def test_f3_text_with_two_lots_says_their_exits_are_held():
    posts = [HALTED_CLOSE, REOPEN, HALTED_CLOSE, {"text": ANNOUNCED, "restart": True, "follow": True}, CLOSE]
    run = run_sequence(posts, follow=None, alerts=True)
    assert _reasons(run[5]) == [["SOURCE_AMBIGUITIES", MULTI]]
    for detail in run[5]["alert_details"].values():
        assert "2 lots of stated-closed ideas are held on TLT LONG" in detail and MULTI in detail
        assert "acts on this lot" not in detail


def test_f3_text_when_the_publisher_opens_another_month_says_it_refers_to_that_idea():
    posts = [{"text": QOIL_CLOSE, "halt": True}, "$QOIL: We closed our long at 71.37.",
             "We are now long $QOIL Jun 2026 at 70.12. Stop 68.90. Target 74.00.", QOIL_CLOSE]
    on = run_sequence(posts, follow=True, context="long_qoil", alerts=True)
    assert "acts on this lot" in on[2]["alert_details"][KEY]
    detail = on[3]["alert_details"][KEY]
    assert "The publisher's book has its own open idea 9003:a1 on QOIL LONG" in detail   # the publisher's code
    assert "acts on this lot" not in detail
    assert on[4]["orders"] == [] and _open(on[4])                 # the close went to the June idea


def test_f3_text_after_a_rollback_says_nothing_acts_on_the_lot_and_still_resolves():
    posts = [HALTED_CLOSE, ANNOUNCED, {"text": "$TLT: Rough session for bonds.", "restart": True, "follow": False},
             {"text": "$TLT: Rough session for bonds.", "market": "85.50"}]
    run = run_sequence(posts, follow=True, alerts=True)
    detail = run[3]["alert_details"][KEY]
    assert ("The switch follow_confirmed_positions is off: the publisher's exits and stop changes do not act "
            "on this lot") in detail
    assert _kinds(run[3]) == 0                                     # refreshed, not notified
    assert run[4]["position"] == [] and _open(run[4]) == []       # the stop filled: resolved with the switch off


def test_f3_switch_off_never_opens_one(tmp_path):
    run = _drive(tmp_path, [CLOSE, ANNOUNCED], follow=False)
    try:
        assert _exit_alerts(run) == [] and _rows(run) == [] and run.store.get("exit_reports_of_held_lots") is None
    finally:
        run.close()


@pytest.mark.parametrize("report, may_concern", [
    ("$QOIL: We closed our Jun 2026 long at 71.37.", True),    # another month: kept, it may concern the lot
    ("$QOIL: We closed our Aug 2026 long at 71.37.", True),
    ("$QOIL: We closed our Jul 2026 long at 71.37.", False),   # the lot's own month
    ("$QOIL: We closed our long at 71.37.", False),            # no month named
])
def test_f4_a_report_naming_another_month_is_never_dropped_and_is_worded_as_uncertain(report, may_concern):
    """Review round 5 (G2): a report is never kept from the lot for the month it names; naming only
    another contract month, it is recorded and the alert says it may concern the idea (F4: the text
    never states that such a report concerns this idea)."""
    on = run_sequence([{"text": QOIL_CLOSE, "halt": True}, report], follow=True, context="long_qoil", alerts=True)
    assert on[2]["orders"] == [] and _statuses(on[2]) == [("CLOSE", "RECONCILE")]
    assert _open(on[2]) == [f"{KEY} {KIND} n=1"] and len(on[2]["report_events"]) == 1
    detail = on[2]["alert_details"][KEY]
    assert ("an exit that may concern this idea" in detail) is may_concern
    assert ("an exit of this idea" in detail) is not may_concern
    assert ("1 of them name only contract months other than this lot's" in detail) is may_concern


JUL = '{"symbol": "QOF", "asset_class": "FUTURE", "sec_type": "FUT", "expiry": "20260708"}'
UNMATCHED_NOTE = ("{n} of them name a contract month not matched to this lot's (more than one month, a date, a "
                  "month after a word about time, or a month or number that could not be read)")


@pytest.mark.parametrize("clause, expected", [
    ("$QOIL: We closed our long at 71.37.", "NONE"),
    ("$QOIL: We closed our Jul 2026 long at 71.37.", "OWN"),
    ("$QOIL: We closed our QOFN6 long at 71.37.", "OWN"),
    ("$QOIL: We closed our Jun 2026 long at 71.37.", "OTHER"),
    ("$QOIL: We closed our Aug contract long at 71.37.", "OTHER"),
    ("$QOIL: We closed our July long at 71.37.", "UNMATCHED"),              # the word is not read
    ("$QOIL: We closed our Jun long at 71.37.", "UNMATCHED"),
    ("$QOIL: We closed our Jul 2026 and Aug 2026 longs at 71.37.", "UNMATCHED"),   # two, one its own
    ("On Jun 30 we closed our $QOIL long at 71.37.", "UNMATCHED"),           # a day, not a contract year
])
def test_f4_report_month_unit(clause, expected):
    from tradingbot.runtime.service import _report_month
    assert _report_month(clause, JUL) == expected
    assert _report_month("$QOIL: We closed our Jul 2026 long at 71.37.", None) == "UNMATCHED"   # month unknown


@pytest.mark.parametrize("report", [
    "$QOIL: We closed our July long at 71.37.",
    "$QOIL: We closed our Jun long at 71.37.",
    "$QOIL: We closed our Jul 2026 and Aug 2026 longs at 71.37.",
    "On Jun 30 we closed our $QOIL long at 71.37.",
])
def test_f4_c2_an_unmatched_month_is_kept_for_the_lot_and_says_so(report):
    on = run_sequence([{"text": QOIL_CLOSE, "halt": True}, report], follow=True, context="long_qoil", alerts=True)
    assert on[2]["orders"] == [] and _open(on[2]) == [f"{KEY} {KIND} n=1"] and len(on[2]["report_events"]) == 1
    assert (UNMATCHED_NOTE.format(n=1)) in on[2]["alert_details"][KEY]


def test_f4_c2_a_report_of_the_lots_own_month_carries_no_caveat():
    on = run_sequence([{"text": QOIL_CLOSE, "halt": True}, "$QOIL: We closed our Jul 2026 long at 71.37."],
                      follow=True, context="long_qoil", alerts=True)
    assert "not matched" not in on[2]["alert_details"][KEY]


def test_f4_n1_a_stock_report_that_mentions_a_month_is_never_dropped():
    on = run_sequence([HALTED_CLOSE, "$TLT: We closed our Jun 2026 long at $88.50."], follow=True, alerts=True)
    assert on[2]["orders"] == [] and _open(on[2]) == [f"{KEY} {KIND} n=1"]
    assert "not matched" not in on[2]["alert_details"][KEY]


def test_n17_stored_reports_are_dropped_when_the_lot_goes_flat(tmp_path):
    run = _drive(tmp_path, [CLOSE, ANNOUNCED, ANNOUNCED, CLOSE])
    try:
        assert run.service.coordinator.ledger()[0].quantity == 0
        assert run.store.get("exit_reports_of_held_lots") == {} and _exit_alerts(run) == [(KEY, False, 1)]
    finally:
        run.close()


def test_c1_a_check_failing_every_cycle_raises_one_alert_and_journals_first_failure_and_recovery(tmp_path):
    from tradingbot.runtime.service import EXIT_REPORT_CHECK_KEY
    holder = {}

    def break_check(run):
        real = run.service._check_exit_reports
        holder["real"] = real

        def broken(now):
            raise RuntimeError("invented persistent fault")
        run.service._check_exit_reports = broken
    run = _drive(tmp_path, [CLOSE, ANNOUNCED], hooks={2: break_check})
    try:
        run.run_until(700)                                         # about 110 failing cycles
        events = [e["event"] for e in run.store.events() if e["event"].startswith("EXIT_REPORT_CHECK")]
        assert events == ["EXIT_REPORT_CHECK_FAILED"]              # the first failure only
        [alert] = run.store.open_alerts_under(EXIT_REPORT_CHECK_KEY)
        assert alert["kind"] == "EXIT_REPORT_CHECK_FAILED" and "1 recorded report(s) wait" in alert["detail"]
        assert [k for k, _, _ in run.notifier.sent].count("EXIT_REPORT_CHECK_FAILED") == 1
        assert _exit_alerts(run) == []                             # the report is waiting, not lost
        run.service._check_exit_reports = holder["real"]           # the fault goes away
        run.run_until(760)
        events = [e["event"] for e in run.store.events() if e["event"].startswith("EXIT_REPORT_CHECK")]
        assert events == ["EXIT_REPORT_CHECK_FAILED", "EXIT_REPORT_CHECK_RECOVERED"]
        assert run.store.open_alerts_under(EXIT_REPORT_CHECK_KEY) == []
        assert _exit_alerts(run) == [(KEY, True, 1)] and _sent(run) == 1
    finally:
        run.close()


def test_c1_a_working_check_writes_nothing_for_the_failure_alert(tmp_path):
    run = _drive(tmp_path, [CLOSE, ANNOUNCED])
    try:
        run.run_until(300)
        assert [e for e in run.store.events() if e["event"].startswith("EXIT_REPORT_CHECK")] == []
        assert [a for a in run.store.alerts() if a["key"].startswith("EXIT_REPORT_CHECK")] == []
    finally:
        run.close()


@pytest.mark.parametrize("text", ["$TLT: We have raised our stop to $87.15.", "We bought $TLT at $88.15."])
def test_f5_r6_a_past_tense_statement_that_is_not_an_exit_is_not_a_report(text):
    interp, _ = _interp(_context(), LONG2)
    post = _sp(text, 10)
    out = interp.interpret(post)
    assert out.classifications[0].message_class == MessageClass.RETROSPECTIVE
    assert out.classifications[0].underlying not in (Action.CLOSE, Action.REDUCE)
    assert interp.reported_held_lots(post, out, LONG2) == []


def test_f5_r8_an_opposite_side_report_names_no_lot():
    interp, _ = _interp(_context(), LONG2)
    post = _sp("$TLT: Most of the short was covered at $84.20.", 10)
    out = interp.interpret(post)
    assert out.classifications[0].side == PositionSide.SHORT
    assert interp.reported_held_lots(post, out, LONG2) == []


def test_f5_r2_the_ai_backend_reading_is_never_a_report():
    interp, _ = _interp(_context(), LONG2)
    post = _sp(ANNOUNCED, 10)
    out = interp.interpret(post).model_copy(update={"backend": "ai"})
    assert interp.reported_held_lots(post, out, LONG2) == []


def test_f5_r7_a_lot_reported_twice_in_one_post_is_named_once():
    text = f"{ANNOUNCED} {RECAP}"
    interp, _ = _interp(_context(), LONG2)
    post = _sp(text, 10)
    out = interp.interpret(post)
    assert [c.message_class for c in out.classifications] == [MessageClass.RETROSPECTIVE] * 2
    assert interp.reported_held_lots(post, out, LONG2) == [("a1", "o:a1")]
    on = run_sequence([HALTED_CLOSE, text], follow=True, alerts=True)
    assert len(on[2]["report_events"]) == 1 and "1 time(s)" in on[2]["alert_details"][KEY]


def test_f5_s3_an_alert_no_channel_accepted_is_delivered_again_exactly_once(tmp_path):
    from confirmed_position_harness import RecordingNotifier
    rec, refused = RecordingNotifier(), {"n": 0}
    real = rec.notify

    def flaky(kind, title, message):
        if kind == KIND and refused["n"] < 3:
            refused["n"] += 1
            return False
        return real(kind, title, message)
    rec.notify = flaky
    run = _drive(tmp_path, [CLOSE, ANNOUNCED], notifier=rec)
    try:
        run.run_until(300)
        assert refused["n"] == 3 and _sent(run) == 1 and _exit_alerts(run) == [(KEY, True, 1)]
    finally:
        run.close()


def test_f5_s14_the_cycle_check_reads_only_its_own_alerts(tmp_path):
    run = _drive(tmp_path, [CLOSE, ANNOUNCED])
    try:
        now = run.clock.now()
        run.store.open_alert("INVENTED:other", "INVENTED_KIND", "invented other alert", now)
        assert [a["key"] for a in run.store.open_alerts_under("EXIT_REPORTED_HELD:")] == [KEY]
        run.run_until(300)
        assert [m for k, t, m in run.notifier.sent if "invented other alert" in m] == []
        assert [a["notified"] for a in run.store.alerts(open_only=True) if a["key"] == "INVENTED:other"] == [0]
    finally:
        run.close()


def _lot(**kw):
    from tradingbot.execution.store import LedgerPosition
    from tradingbot.models import AssetClass
    base = {"idea_id": "9000:a1", "symbol": "TLT", "asset_class": AssetClass.ETF,
            "position_side": PositionSide.LONG, "quantity": 2, "stop_price": "86.00", "stop_ref": "R.STP",
            "status": "OPEN", "protection": "CONFIRMED", "updated_at": T0}
    return LedgerPosition(**{**base, **kw})


@pytest.mark.parametrize("kw, expected", [
    ({}, "confirmed stop working: R.STP at 86.00"),
    ({"protection": "UNKNOWN"}, "no confirmed stop (protection UNKNOWN)"),
    ({"protection": "UNPROTECTED"}, "no confirmed stop (protection UNPROTECTED)"),
    ({"protection": None}, "no confirmed stop (protection UNKNOWN)"),
    ({"stop_ref": None}, "no confirmed stop (protection CONFIRMED)"),
])
def test_f5_s6_confirmed_stop_is_claimed_only_when_confirmed(kw, expected):
    from tradingbot.runtime.service import exit_report_detail
    text = exit_report_detail(_lot(**kw), {"reports": ["9002:1:a1"]}, ("REACHES", None))
    assert expected in text
    assert ("confirmed stop working" in text) is (expected.startswith("confirmed"))


@pytest.mark.parametrize("reach, phrase", [
    (("REACHES", None), "acts on this lot through the gateway's usual checks"),
    (("MULTIPLE", 3), "3 lots of stated-closed ideas are held on TLT LONG"),
    (("OTHER_IDEA", "x:a1"), "has its own open idea x:a1 on TLT LONG"),
    (("OTHER_IDEA", 2), "has 2 open ideas on TLT LONG"),
    (("OFF", None), "follow_confirmed_positions is off"),
])
def test_f3_each_state_has_its_own_sentence(reach, phrase):
    from tradingbot.runtime.service import exit_report_detail
    text = exit_report_detail(_lot(), {"reports": ["9002:1:a1", "9003:1:a1"]}, reach)
    assert phrase in text and "2 time(s) (first: source 9002 r1 a1)" in text
    assert ("acts on this lot" in text) is (reach[0] == "REACHES")


def test_lot_reach_states():
    interp, _ = _interp(_context(), LONG2)
    at = T0 + timedelta(minutes=10)
    assert interp.lot_reach("o:a1", LONG2, at) == ("REACHES", None)
    interp, _ = _interp(_reopened_context(), LONG2)
    assert interp.lot_reach("o:a1", LONG2, at) == ("REACHES", None)               # R4
    assert _interp(_reopened_context(), FUT_LOT)[0].lot_reach("o:a1", FUT_LOT, at) == ("OTHER_IDEA", "x:a1")
    assert TklInterpreter(context=_context()).lot_reach("o:a1", LONG2, at) == ("OFF", None)


# ----------------------------------------------------------------------------- review round 4

def _two_lots_reported(tmp_path, hooks=None):
    """Two legacy lots (9000:a1, 9002:a1) built with the switch off, then a report with it on."""
    from confirmed_position_harness import OFFSET, RecordingNotifier, SequenceRun
    texts = [OPENERS["long"], CLOSE, REOPEN, CLOSE, ANNOUNCED]
    run = SequenceRun(tmp_path, texts, follow=None, notifier=RecordingNotifier())
    for i in range(len(texts)):
        if i == 4:
            run.restart(follow=True)
        if hooks and i in hooks:
            hooks[i](run)
        if i in (1, 3):
            run.config.paths.halt_file.write_text("invented halt\n", encoding="utf-8")
        run.run_until(OFFSET * i + OFFSET / 2)
        if i in (1, 3):
            run.config.paths.halt_file.unlink()
    return run


def test_r4_1_one_lot_whose_text_fails_never_holds_back_the_other(tmp_path, monkeypatch):
    import tradingbot.runtime.service as svcmod
    real, broken = svcmod.exit_report_detail, {"on": True}

    def detail(p, *a, **k):
        if p.idea_id == "9000:a1" and broken["on"]:
            raise RuntimeError("invented fault for one lot")
        return real(p, *a, **k)
    monkeypatch.setattr(svcmod, "exit_report_detail", detail)
    run = _two_lots_reported(tmp_path)
    try:
        run.run_until(700)                                         # many cycles with the fault
        assert _exit_alerts(run) == [("EXIT_REPORTED_HELD:9002:a1", True, 1)]   # the other lot opened
        [failing] = run.store.open_alerts_under("EXIT_REPORT_CHECK:")
        assert "1 recorded report(s) wait" in failing["detail"] and "9000:a1" in failing["detail"]
        assert "9002:a1" not in failing["detail"]
        rows = [e["event"] for e in run.store.events() if e["event"].startswith("EXIT_REPORT_CHECK")]
        assert rows == ["EXIT_REPORT_CHECK_FAILED"]                # no row per cycle
        broken["on"] = False                                       # the fault stops
        run.run_until(760)
        assert sorted(_exit_alerts(run)) == [(KEY, True, 1), ("EXIT_REPORTED_HELD:9002:a1", True, 1)]
        assert run.store.open_alerts_under("EXIT_REPORT_CHECK:") == []
        assert _sent(run) == 2
    finally:
        run.close()


def test_r4_1_a_failing_lot_never_resolves_and_the_other_still_resolves(tmp_path, monkeypatch):
    import tradingbot.runtime.service as svcmod
    real = svcmod.exit_report_detail
    run = _two_lots_reported(tmp_path)
    try:
        assert len(_exit_alerts(run)) == 2

        def detail(p, *a, **k):
            if p.idea_id == "9000:a1":
                raise RuntimeError("invented fault for one lot")
            return real(p, *a, **k)
        monkeypatch.setattr(svcmod, "exit_report_detail", detail)
        with run.service.coordinator.store.tx() as c:                # the other lot goes flat
            c.execute("UPDATE exec_positions SET quantity=0, status='CLOSED' WHERE idea_id='9002:a1'")
        run.run_until(400)
        assert sorted(_exit_alerts(run)) == [(KEY, True, 1), ("EXIT_REPORTED_HELD:9002:a1", False, 1)]
    finally:
        run.close()


def test_r4_2_a_report_with_an_unmatched_month_says_it_may_concern_the_idea():
    report = "$QOIL: We closed our Jul 2026 and Aug 2026 longs at 71.37."
    on = run_sequence([{"text": QOIL_CLOSE, "halt": True}, report], follow=True, context="long_qoil", alerts=True)
    detail = on[2]["alert_details"][KEY]
    assert "the publisher reported an exit that may concern this idea, whose close it had stated" in detail
    assert "the publisher reported an exit of this idea" not in detail
    assert "1 of them name a contract month not matched to this lot's" in detail
    [message] = on[2]["notified_text"]
    assert "may concern this idea" in message


def test_r4_2_the_plain_wording_stays_for_no_month_or_the_lots_own():
    for report in ("$QOIL: We closed our long at 71.37.", "$QOIL: We closed our Jul 2026 long at 71.37."):
        on = run_sequence([{"text": QOIL_CLOSE, "halt": True}, report], follow=True, context="long_qoil",
                          alerts=True)
        detail = on[2]["alert_details"][KEY]
        assert "the publisher reported an exit of this idea, whose close it had stated" in detail
        assert "may concern" not in detail and "not matched" not in detail


def test_r4_2_unit_wording_conditional_only_when_every_report_is_unmatched():
    from tradingbot.runtime.service import exit_report_detail
    lot = _lot(contract=JUL)
    mixed = exit_report_detail(lot, {"reports": ["9002:1:a1", "9003:1:a1"], "unmatched": ["9003:1:a1"]},
                               ("REACHES", None))
    assert "reported an exit of this idea" in mixed and "1 of them name a contract month not matched" in mixed
    only = exit_report_detail(lot, {"reports": ["9003:1:a1"], "unmatched": ["9003:1:a1"]}, ("REACHES", None))
    assert "reported an exit that may concern this idea" in only and "of this idea," not in only


@pytest.mark.parametrize("clause, expected", [
    # an ISO date is read as uncertain: kept for the lot, with the caveat
    ("$QOIL: Our Aug 2026 long was closed on 2026-06-30 at 71.43.", "UNMATCHED"),
    ("$QOIL: Our long was closed on 2026-07-08 at 71.43.", "UNMATCHED"),
    # a month the reader cannot read is uncertain
    ("$QOIL: Our Jun long was closed at 71.43.", "UNMATCHED"),
    # slash-separated months: one of them the lot's own, and neither
    ("$QOIL: We closed our Jul/Aug 2026 spread at 71.41.", "UNMATCHED"),
    ("$QOIL: We closed our Aug/Sep 2026 spread at 71.41.", "UNMATCHED"),
])
def test_r4_3_month_rule_iso_dates_unreadable_and_slash_months(clause, expected):
    from tradingbot.runtime.service import _report_month
    assert _report_month(clause, JUL) == expected


@pytest.mark.parametrize("report", [
    "$QOIL: Our Aug 2026 long was closed on 2026-06-30 at 71.43.",
    "$QOIL: Our Jun long was closed at 71.43.",
    "$QOIL: We closed our Jul/Aug 2026 spread at 71.41.",
    "$QOIL: We closed our Aug/Sep 2026 spread at 71.41.",
])
def test_r4_3_those_reports_are_kept_for_the_lot_with_the_caveat_end_to_end(report):
    on = run_sequence([{"text": QOIL_CLOSE, "halt": True}, report], follow=True, context="long_qoil", alerts=True)
    assert on[2]["orders"] == [] and _open(on[2]) == [f"{KEY} {KIND} n=1"]
    detail = on[2]["alert_details"][KEY]
    assert "may concern this idea" in detail and "not matched to this lot's" in detail


# ----------------------------------------------------------------------------- review round 5

def _check_rows(run):
    return [(e["event"], e["detail"]) for e in run.store.events() if e["event"].startswith("EXIT_REPORT_CHECK")]


def _failing(run):
    return {a["key"]: a["detail"] for a in run.store.open_alerts_under("EXIT_REPORT_CHECK:")}


def _check_sent(run, since=0):
    return [m for k, _, m in run.notifier.sent[since:] if k == "EXIT_REPORT_CHECK_FAILED"]


LOT2 = "9002:a1"


def test_r5_g1_a_lot_that_starts_failing_later_is_notified_and_journaled_at_once(tmp_path, monkeypatch):
    """G1: each failing lot has its own failure alert, so a lot that starts failing while another
    already fails is told at once (not at the hourly re-alert) and journaled once, with its own error
    type (G8) and its own waiting count; each resolves, and is journaled, when that lot recovers."""
    import tradingbot.runtime.service as svcmod
    real, faults = svcmod.exit_report_detail, {}

    def detail(p, *a, **k):
        if p.idea_id in faults:
            raise faults[p.idea_id]("invented fault for one lot")
        return real(p, *a, **k)
    monkeypatch.setattr(svcmod, "exit_report_detail", detail)
    run = _two_lots_reported(tmp_path)
    try:
        assert len(_exit_alerts(run)) == 2 and _sent(run) == 2 and _failing(run) == {}
        faults[LOT2] = ValueError                                  # lot 2 starts failing
        run.run_until(330)
        assert list(_failing(run)) == [f"EXIT_REPORT_CHECK:FAILED:{LOT2}"] and len(_check_sent(run)) == 1
        mark = len(run.notifier.sent)
        faults[HELD] = LookupError                                 # a cycle later, lot 1 starts failing too
        run.run_until(345)
        [told] = _check_sent(run, mark)                            # told at once, in its own message
        assert f"fails for lot {HELD}; 1 recorded report(s) wait for it" in told and "(LookupError)" in told
        assert LOT2 not in told
        run.run_until(900)                                         # about 110 failing cycles
        failing = _failing(run)
        assert sorted(failing) == [f"EXIT_REPORT_CHECK:FAILED:{HELD}", f"EXIT_REPORT_CHECK:FAILED:{LOT2}"]
        assert f"fails for lot {LOT2}; 1 recorded report(s) wait for it" in failing[f"EXIT_REPORT_CHECK:FAILED:{LOT2}"]
        assert "(ValueError)" in failing[f"EXIT_REPORT_CHECK:FAILED:{LOT2}"]
        assert HELD not in failing[f"EXIT_REPORT_CHECK:FAILED:{LOT2}"]
        assert _check_rows(run) == [("EXIT_REPORT_CHECK_FAILED", {"error": "ValueError", "idea_id": LOT2}),
                                    ("EXIT_REPORT_CHECK_FAILED", {"error": "LookupError", "idea_id": HELD})]
        assert len(_check_sent(run)) == 2                          # no row and no message per cycle
        del faults[LOT2]                                           # lot 2 recovers, lot 1 still fails
        run.run_until(910)
        assert list(_failing(run)) == [f"EXIT_REPORT_CHECK:FAILED:{HELD}"]
        assert _check_rows(run)[2:] == [("EXIT_REPORT_CHECK_RECOVERED", {"idea_id": LOT2})]
        del faults[HELD]
        run.run_until(1200)
        assert _failing(run) == {} and len(_check_sent(run)) == 2
        assert _check_rows(run)[3:] == [("EXIT_REPORT_CHECK_RECOVERED", {"idea_id": HELD})]
        assert sorted(_exit_alerts(run)) == [(KEY, True, 1), (f"EXIT_REPORTED_HELD:{LOT2}", True, 1)]
        assert _sent(run) == 2                                     # each lot's alert notified once in all
    finally:
        run.close()


def test_r5_g1_a_whole_failure_keeps_the_failing_lots_alerts_open(tmp_path, monkeypatch):
    """While the check fails as a whole no lot is evaluated: a lot's failure alert stays open through
    it, and the whole failure has its own alert, journaled at its start and at its end."""
    import tradingbot.runtime.service as svcmod
    real, faults = svcmod.exit_report_detail, {LOT2}

    def detail(p, *a, **k):
        if p.idea_id in faults:
            raise RuntimeError("invented fault for one lot")
        return real(p, *a, **k)
    monkeypatch.setattr(svcmod, "exit_report_detail", detail)
    run = _two_lots_reported(tmp_path)
    try:
        run.run_until(330)
        real_check, box = run.service._check_exit_reports, {"on": True}

        def check(now):
            if box["on"]:
                raise OSError("invented: the ledger cannot be read")
            return real_check(now)
        run.service._check_exit_reports = check
        run.run_until(400)
        failing = _failing(run)
        assert sorted(failing) == ["EXIT_REPORT_CHECK:FAILED", f"EXIT_REPORT_CHECK:FAILED:{LOT2}"]
        assert "fails as a whole; 2 recorded report(s) wait" in failing["EXIT_REPORT_CHECK:FAILED"]
        box["on"] = False
        run.run_until(410)
        assert list(_failing(run)) == [f"EXIT_REPORT_CHECK:FAILED:{LOT2}"]     # lot 2 still fails
        assert _check_rows(run) == [("EXIT_REPORT_CHECK_FAILED", {"error": "RuntimeError", "idea_id": LOT2}),
                                    ("EXIT_REPORT_CHECK_FAILED", {"error": "OSError", "scope": "WHOLE"}),
                                    ("EXIT_REPORT_CHECK_RECOVERED", {"scope": "WHOLE"})]
    finally:
        run.close()


def test_r5_g6_a_failing_resolution_step_is_named_as_such(tmp_path):
    """G6 and round-6 S2: a failure of the shared resolution step has its own alert, not "as a whole":
    every held lot was handled. The step resolves first and stores the shortened reports after, so
    while it fails the flat lot's recorded reports are kept (as the text says) and its alert stays open."""
    run = _two_lots_reported(tmp_path)
    try:
        real, box = run.store.resolve_alerts, {"on": True}

        def resolve(at, *, keep, prefix):
            if box["on"] and prefix == "EXIT_REPORTED_HELD:":
                raise RuntimeError("invented: resolving fails")
            return real(at, keep=keep, prefix=prefix)
        run.store.resolve_alerts = resolve
        with run.service.coordinator.store.tx() as c:              # lot 2 goes flat
            c.execute("UPDATE exec_positions SET quantity=0, status='CLOSED' WHERE idea_id=?", (LOT2,))
        run.run_until(400)
        failing = _failing(run)
        assert list(failing) == ["EXIT_REPORT_CHECK:RESOLVING"]
        text = failing["EXIT_REPORT_CHECK:RESOLVING"]
        assert "fails in its shared resolution step" in text and "as a whole" not in text
        assert "the recorded reports are kept" in text
        assert sorted(run.store.get("exit_reports_of_held_lots")) == [HELD, LOT2]      # kept, as it says
        assert sorted(_exit_alerts(run)) == [(KEY, True, 1), (f"EXIT_REPORTED_HELD:{LOT2}", True, 1)]
        box["on"] = False
        run.run_until(410)
        assert sorted(_exit_alerts(run)) == [(KEY, True, 1), (f"EXIT_REPORTED_HELD:{LOT2}", False, 1)]
        assert sorted(run.store.get("exit_reports_of_held_lots")) == [HELD]            # dropped once it works
        assert _failing(run) == {}
        assert _check_rows(run) == [("EXIT_REPORT_CHECK_FAILED", {"error": "RuntimeError", "scope": "RESOLVING"}),
                                    ("EXIT_REPORT_CHECK_RECOVERED", {"scope": "RESOLVING"})]
    finally:
        run.close()


def test_r6_s2_a_failing_write_after_resolving_keeps_the_reports_and_says_so(tmp_path):
    """Round-6 S2, the other half of the step: resolving works, storing the shortened reports fails.
    The flat lot's alert is resolved and its recorded reports are kept until the write works."""
    run = _two_lots_reported(tmp_path)
    try:
        real, box = run.store.put, {"on": True}

        def put(key, value, at, **k):
            if box["on"] and key == "exit_reports_of_held_lots":
                raise RuntimeError("invented: the write fails")
            return real(key, value, at, **k)
        run.store.put = put
        with run.service.coordinator.store.tx() as c:              # lot 2 goes flat
            c.execute("UPDATE exec_positions SET quantity=0, status='CLOSED' WHERE idea_id=?", (LOT2,))
        run.run_until(400)
        failing = _failing(run)
        assert list(failing) == ["EXIT_REPORT_CHECK:RESOLVING"]
        assert "the recorded reports are kept" in failing["EXIT_REPORT_CHECK:RESOLVING"]
        assert sorted(run.store.get("exit_reports_of_held_lots")) == [HELD, LOT2]
        assert sorted(_exit_alerts(run)) == [(KEY, True, 1), (f"EXIT_REPORTED_HELD:{LOT2}", False, 1)]
        box["on"] = False
        run.run_until(410)
        assert sorted(run.store.get("exit_reports_of_held_lots")) == [HELD] and _failing(run) == {}
    finally:
        run.close()


def test_r6_n2_a_whole_failure_after_a_resolving_failure_is_told_and_journaled(tmp_path):
    """Round-6 N2: the check failing as a whole and its resolution step failing are two alerts, so a
    change from one to the other is notified and journaled, and each recovery names its scope."""
    run = _two_lots_reported(tmp_path)
    try:
        real_resolve, real_check, box = run.store.resolve_alerts, run.service._check_exit_reports, {"on": "R"}

        def resolve(at, *, keep, prefix):
            if box["on"] == "R" and prefix == "EXIT_REPORTED_HELD:":
                raise RuntimeError("invented: resolving fails")
            return real_resolve(at, keep=keep, prefix=prefix)

        def check(now):
            if box["on"] == "W":
                raise OSError("invented: the ledger cannot be read")
            return real_check(now)
        run.store.resolve_alerts, run.service._check_exit_reports = resolve, check
        mark = len(run.notifier.sent)
        run.run_until(300)
        box["on"] = "W"
        run.run_until(320)
        assert sorted(_failing(run)) == ["EXIT_REPORT_CHECK:FAILED", "EXIT_REPORT_CHECK:RESOLVING"]
        assert len(_check_sent(run, mark)) == 2
        box["on"] = None
        run.run_until(330)
        assert _failing(run) == {}
        assert _check_rows(run) == [("EXIT_REPORT_CHECK_FAILED", {"error": "RuntimeError", "scope": "RESOLVING"}),
                                    ("EXIT_REPORT_CHECK_FAILED", {"error": "OSError", "scope": "WHOLE"}),
                                    ("EXIT_REPORT_CHECK_RECOVERED", {"scope": "WHOLE"}),
                                    ("EXIT_REPORT_CHECK_RECOVERED", {"scope": "RESOLVING"})]
    finally:
        run.close()


def test_r5_p2_unreadable_stored_reports_never_resolve_the_alert_of_a_flat_lot(tmp_path):
    """The documented behaviour behind mutant P2: a lot that cannot be evaluated (here the stored
    reports are a JSON list) keeps its alert open even when the ledger is flat, and its failure alert
    says the number of waiting reports is unknown. Once the value is readable again the alert resolves."""
    run = _drive(tmp_path, [CLOSE, ANNOUNCED])
    try:
        assert _exit_alerts(run) == [(KEY, True, 1)]
        run.store.put("exit_reports_of_held_lots", [HELD], run.clock.now())
        with run.service.coordinator.store.tx() as c:
            c.execute("UPDATE exec_positions SET quantity=0, status='CLOSED' WHERE idea_id=?", (HELD,))
        run.run_until(400)
        assert _exit_alerts(run) == [(KEY, True, 1)]
        failing = _failing(run)
        assert list(failing) == [f"EXIT_REPORT_CHECK:FAILED:{HELD}"]
        assert "an unknown number of recorded report(s) wait for it" in failing[f"EXIT_REPORT_CHECK:FAILED:{HELD}"]
        run.store.put("exit_reports_of_held_lots", {}, run.clock.now())
        run.run_until(410)
        assert _exit_alerts(run) == [(KEY, False, 1)] and _failing(run) == {}
    finally:
        run.close()


def test_r5_unit_failure_texts():
    from tradingbot.runtime.service import exit_report_check_text
    waiting = {HELD: 3, LOT2: 5}
    lot = exit_report_check_text("LOT", LOT2, KeyError("x"), waiting)
    assert lot.startswith("EXIT_REPORT_CHECK_FAILED (KeyError): ") and f"for lot {LOT2}; 5 recorded" in lot
    assert HELD not in lot and "Every other lot is handled as usual" in lot
    assert "an unknown number of recorded report(s) wait for it" in exit_report_check_text("LOT", LOT2, KeyError(), None)
    assert "0 recorded report(s) wait for it" in exit_report_check_text("LOT", "9009:a1", KeyError(), waiting)
    whole = exit_report_check_text("WHOLE", None, OSError(), waiting)
    assert "(OSError)" in whole and "fails as a whole; 8 recorded report(s) wait" in whole
    resolving = exit_report_check_text("RESOLVING", None, RuntimeError(), waiting)
    assert "fails in its shared resolution step" in resolving and "as a whole" not in resolving
    assert "the recorded reports are kept and its EXIT_REPORTED_POSITION_STILL_HELD alert may stay open" in resolving
    assert all("Orders and protection are not affected" in t for t in (lot, whole, resolving))


# Invented report clauses on the July 2026 QOIL lot (odd levels, used only here).
U1 = "$QOIL: We closed our Jun long at 71.19."                    # a month word not read
U2 = "$QOIL: We closed our long on 2026-06-29 at 71.17."          # an ISO date
M1 = "$QOIL: We closed our Jul 2026 long at 71.13."               # the lot's own month
O1 = "$QOIL: We closed our Sep 2026 long at 71.09."               # only another month


@pytest.mark.parametrize("reports, first_may, final_may, notes", [
    ([U1, M1], True, False, [UNMATCHED_NOTE.format(n=1)]),
    ([M1, U1], False, False, [UNMATCHED_NOTE.format(n=1)]),
    ([U1, U2], True, True, [UNMATCHED_NOTE.format(n=2)]),
    ([O1, U1], True, True, ["1 of them name only contract months other than this lot's", UNMATCHED_NOTE.format(n=1)]),
])
def test_r5_wording_follows_every_report_of_the_lot(reports, first_may, final_may, notes):
    """Mutants Q12 and Q13: "may concern" holds exactly while no report names the lot's own month
    clearly (or names none), over two reports on one lot, in either order."""
    on = run_sequence([{"text": QOIL_CLOSE, "halt": True}, *reports], follow=True, context="long_qoil", alerts=True)
    [first] = on[2]["notified_text"]
    assert ("an exit that may concern this idea" in first) is first_may
    assert on[3]["notified_text"] == []                            # never notified a second time
    final = on[3]["alert_details"][KEY]
    assert ("an exit that may concern this idea" in final) is final_may
    assert ("an exit of this idea" in final) is not final_may
    assert "2 time(s)" in final and all(n in final for n in notes)
    assert on[2]["orders"] == on[3]["orders"] == [] and len(on[3]["report_events"]) == 2


@pytest.mark.parametrize("clause, expected", [
    # G2: a month and year next to a day is a date
    ("$QOIL: We closed our long on 29 Jun 2026 at 71.29.", "UNMATCHED"),
    ("$QOIL: We closed our long on 7 Jul 2026 at 71.29.", "UNMATCHED"),           # the lot's month, as a date
    ("$QOIL: We closed our long on the 29th of June 2026 at 71.29.", "UNMATCHED"),
    ("$QOIL: We closed our long on June 29, 2026 at 71.29.", "UNMATCHED"),
    # G2: a month after a word about when something happened
    ("$QOIL: We closed the long we opened in Jun 2026 at 71.33.", "UNMATCHED"),
    ("$QOIL: We closed the long we opened in Jul 2026 at 71.33.", "UNMATCHED"),
    ("$QOIL: We closed our long at 71.31, the best invented trade since March 2026.", "UNMATCHED"),
    ("$QOIL: We closed our long held from mid-Jun 2026 at 71.31.", "UNMATCHED"),
    ("$QOIL: We closed our long held since 2026-06 at 71.31.", "UNMATCHED"),
    # G3: numbers shaped like months that are not read
    ("$QOIL: We closed our 2026-08/2026-09 spread at 71.27.", "UNMATCHED"),
    ("$QOIL: We closed our 2026-07/2026-08 spread at 71.27.", "UNMATCHED"),
    ("$QOIL: We closed our 202608/202609 spread at 71.23.", "UNMATCHED"),
    ("$QOIL: We closed our 08/2026-09/2026 spread at 71.21.", "UNMATCHED"),
    ("$QOIL: We closed our long on 2026/06/29 at 71.21.", "UNMATCHED"),
    ("$QOIL: We closed our long on 29/06/2026 at 71.21.", "UNMATCHED"),
    ("$QOIL: We closed our long on 06/29/2026 at 71.21.", "UNMATCHED"),
    ("$QOIL: We closed our long on 2026-06-31 at 71.21.", "UNMATCHED"),           # no such day
    # ... also beside the lot's own month, which alone would read OWN (round-5 mutant R19)
    ("$QOIL: We closed our Jul 2026 long and the 2026-08/2026-09 spread at 71.27.", "UNMATCHED"),
    ("$QOIL: We closed our Jul 2026 long on 2026/07/03 at 71.21.", "UNMATCHED"),
    # contract-month forms keep their reading
    ("$QOIL: We closed our Jul 2026 long at 71.29.", "OWN"),
    ("$QOIL: We closed our long in the Jul contract at 71.29.", "OWN"),
    ("$QOIL: We closed our Sep 2026 long at 71.29.", "OTHER"),
    ("$QOIL: We closed our 2026-09 long at 71.29.", "OTHER"),
    ("$QOIL: We closed our QOFU6 long at 71.29.", "OTHER"),
    # a price, a plain year or a number with a decimal point is not a month
    ("$QOIL: We closed our long at 71.29.", "NONE"),
    ("$QOIL: We closed our long at 2026.50.", "NONE"),
    ("$QOIL: We closed our long at 201550.5.", "NONE"),
    ("$QOIL: We closed our best long of 2026 at 71.29.", "NONE"),
])
def test_r5_month_rule_dates_times_and_unread_month_numbers(clause, expected):
    from tradingbot.runtime.service import _report_month
    assert _report_month(clause, JUL) == expected


@pytest.mark.parametrize("report", [
    "$QOIL: We closed our long on 29 Jun 2026 at 71.29.",
    "$QOIL: We closed the long we opened in Jun 2026 at 71.33.",
    "$QOIL: We closed our long at 71.31, the best invented trade since March 2026.",
    "$QOIL: We closed our 2026-08/2026-09 spread at 71.27.",
    "$QOIL: We closed our 202608/202609 spread at 71.23.",
])
def test_r5_g2_g3_such_reports_are_recorded_and_worded_as_uncertain_end_to_end(report):
    on = run_sequence([{"text": QOIL_CLOSE, "halt": True}, report], follow=True, context="long_qoil", alerts=True)
    assert on[2]["orders"] == [] and _statuses(on[2]) == [("CLOSE", "RECONCILE")]
    assert _open(on[2]) == [f"{KEY} {KIND} n=1"] and len(on[2]["report_events"]) == 1
    [message] = on[2]["notified_text"]
    assert "an exit that may concern this idea" in message and UNMATCHED_NOTE.format(n=1) in message
    assert len(on[2]["stops"]) == 1 and on[2]["position"] == on[1]["position"]   # protection untouched


def test_r5_g5_the_caveat_says_when_the_lots_own_month_is_not_recorded():
    from tradingbot.runtime.service import exit_report_detail
    record = {"reports": ["9002:1:a1"], "unmatched": ["9002:1:a1"]}
    unknown = exit_report_detail(_lot(), record, ("REACHES", None))          # no contract recorded
    assert "may concern this idea" in unknown
    assert "1 of them name a month, and the ledger records no contract month for this lot" in unknown
    assert "not matched" not in unknown and "a date" not in unknown
    known = exit_report_detail(_lot(contract=JUL), record, ("REACHES", None))
    assert UNMATCHED_NOTE.format(n=1) in known and "records no contract month" not in known


def test_r5_g1_a_failure_alert_that_cannot_be_raised_never_holds_back_another(tmp_path, monkeypatch):
    """Mutant R9: when raising one lot's failure alert itself fails, the other lot's failure alert is
    still opened and notified, and the cycle goes on."""
    import tradingbot.runtime.service as svcmod
    real = svcmod.exit_report_detail

    def detail(p, *a, **k):
        raise ValueError("invented fault for every lot")
    run = _two_lots_reported(tmp_path)
    try:
        monkeypatch.setattr(svcmod, "exit_report_detail", detail)
        raise_ = run.service.alerter.raise_

        def refusing(key, *a, **k):
            if key == f"EXIT_REPORT_CHECK:FAILED:{LOT2}":
                raise RuntimeError("invented: this alert cannot be written")
            return raise_(key, *a, **k)
        run.service.alerter.raise_ = refusing
        run.run_until(330)                                         # several cycles, none raises
        assert list(_failing(run)) == [f"EXIT_REPORT_CHECK:FAILED:{HELD}"]
        assert len(_check_sent(run)) == 1 and f"for lot {HELD};" in _check_sent(run)[0]
        # journaled once its alert is open: never a row per cycle for the one that cannot be written
        assert _check_rows(run) == [("EXIT_REPORT_CHECK_FAILED", {"error": "ValueError", "idea_id": HELD})]
        monkeypatch.setattr(svcmod, "exit_report_detail", real)
    finally:
        run.close()


# ----------------------------------------------------------------------------- review round 6

JUNE_OPEN = "We are now long $QOIL Jun 2026 at 70.17. Stop 68.93. Target 74.07."
IDEA_NOTE = "1 of them referred to another idea of the publisher (9002:a1)"
SHARED_NOTE = "1 of them were also recorded for another lot held then on this asset and side"
AFTER_NOTE = ("1 of them came after the publisher stated the close of another idea on this asset and side, "
              "later than this one's (9002:a1)")


@pytest.mark.parametrize("report", [
    "We were stopped out of our $QOIL long at 68.93.",            # a stop-triggered report, no month
    "Yesterday we closed our $QOIL long at 70.53.",               # a recap, no month
    "We were stopped out of our $QOIL Jun 2026 long at 68.93.",   # naming the other idea's month
])
def test_r6_s1_a_report_of_another_publisher_idea_is_worded_as_uncertain(report):
    """S1: the report closed the publisher's June idea (the bot never took it); the July lot of the
    stated-closed idea still gets its alert, but the text never says the report was of this idea."""
    on = run_sequence([{"text": QOIL_CLOSE, "halt": True}, JUNE_OPEN, report], follow=True, context="long_qoil",
                      alerts=True)
    assert on[3]["reading"] == ["RETROSPECTIVE/CLOSE P:9002:a1"]
    assert _statuses(on[3]) == [("CLOSE", "RECONCILE")] and on[3]["orders"] == []
    assert on[3]["open_orders"] == on[2]["open_orders"] and on[3]["stop_changes"] == []
    assert any(e.startswith("9002:a1 LONG closed") for e in on[3]["publisher"])
    assert _open(on[3]) == [f"{KEY} {KIND} n=1"] and len(on[3]["report_events"]) == 1
    [message] = on[3]["notified_text"]
    for text in (message, on[3]["alert_details"][KEY]):
        assert "an exit that may concern this idea" in text and "an exit of this idea" not in text
        assert IDEA_NOTE in text


def test_r6_s1_a_report_of_the_lots_own_open_idea_stays_plain():
    """The clause referred to the lot's own idea (a stop-triggered report of an open idea the bot holds):
    that is this idea, and the text says so."""
    on = run_sequence([STOPPED, {"text": "$TLT: Market note only.", "market": "86.50"}], follow=True, alerts=True)
    assert on[1]["reading"] == [f"RETROSPECTIVE/CLOSE P:{HELD}"]
    detail = on[1]["alert_details"][KEY]
    assert "the publisher reported an exit of this idea" in detail and "may concern" not in detail


def test_r6_s1_stock_a_report_of_the_reopened_idea_is_worded_as_uncertain():
    """For a stock too (the choice of round 6): the report closed the publisher's reopened idea, which is
    not this lot's idea, although a current exit of it acts on this lot (the reopening rule)."""
    on = run_sequence([HALTED_CLOSE, REOPEN, ANNOUNCED], follow=True, alerts=True)
    assert on[3]["reading"] == ["RETROSPECTIVE/CLOSE P:9002:a1"] and on[3]["orders"] == []
    detail = on[3]["alert_details"][KEY]
    assert "an exit that may concern this idea" in detail and IDEA_NOTE in detail
    assert "acts on this lot through the gateway's usual checks" in detail
    assert "name a month" not in detail and "contract month" not in detail      # no month reason for a stock


def test_r6_s1_a_report_of_one_lots_own_idea_is_plain_for_it_and_uncertain_for_the_other():
    """Two lots held (the second stacked with the key absent); a stop-triggered report of the second
    lot's open idea: the report is of that lot's idea (plain), and of another idea for the first lot."""
    on = run_sequence([HALTED_CLOSE, REOPEN, {"text": STOPPED, "restart": True, "follow": True}], follow=None,
                      alerts=True)
    assert on[3]["reading"] == ["RETROSPECTIVE/CLOSE P:9002:a1"] and on[3]["orders"] == []
    details = on[3]["alert_details"]
    assert sorted(details) == [KEY, f"EXIT_REPORTED_HELD:{LOT2}"]
    assert "the publisher reported an exit of this idea" in details[f"EXIT_REPORTED_HELD:{LOT2}"]
    assert "of them" not in details[f"EXIT_REPORTED_HELD:{LOT2}"]
    assert "an exit that may concern this idea" in details[KEY] and IDEA_NOTE in details[KEY]


def test_r6_s1_stock_one_clause_recorded_for_two_lots_is_uncertain_for_each(tmp_path):
    run = _two_lots_reported(tmp_path)
    try:
        details = {a["key"]: a["detail"] for a in run.store.alerts(open_only=True)
                   if a["key"].startswith("EXIT_REPORTED_HELD:")}
        assert sorted(details) == [KEY, f"EXIT_REPORTED_HELD:{LOT2}"]
        for detail in details.values():
            assert "an exit that may concern this idea" in detail
        # one reason per report: the first lot's idea was closed before the second's (round 7, S3)
        assert AFTER_NOTE in details[KEY] and SHARED_NOTE not in details[KEY]
        assert SHARED_NOTE in details[f"EXIT_REPORTED_HELD:{LOT2}"]
    finally:
        run.close()


def _two_month_lots(tmp_path, report):
    """The July lot (the opener) and a June lot, both of ideas the publisher stated closed. The mock
    cannot fill the June opening (its roll window), so the June lot is a copy of the July ledger row on
    the June contract, written before the report; the broker does not hold it (its reconciliation,
    roll and protection alerts are expected and not looked at)."""
    from confirmed_position_harness import OFFSET, RecordingNotifier, SequenceRun

    from tradingbot.runtime import mock_multi_asset as mma
    jun = next(c for c in mma.CONTRACTS if c.symbol == "QOF" and (c.expiry or "").startswith("202606"))
    texts = [OPENERS["long_qoil"], QOIL_CLOSE, JUNE_OPEN, QOIL_CLOSE, report]
    run = SequenceRun(tmp_path, texts, follow=True, qoil=True, notifier=RecordingNotifier())
    orders = None
    for i in range(len(texts)):
        if i == 4:
            with run.service.coordinator.store.tx() as c:
                cols = [r[1] for r in c.execute("PRAGMA table_info(exec_positions)")]
                row = dict(zip(cols, c.execute("SELECT * FROM exec_positions WHERE idea_id=?", (HELD,)).fetchone(),
                               strict=True))
                row.update(idea_id=LOT2, contract=jun.model_dump_json(), stop_ref=None, target_ref=None,
                           contract_key=(row["contract_key"] or "").replace("20260708", jun.expiry))
                c.execute(f"INSERT INTO exec_positions ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                          [row[k] for k in cols])
            orders = sorted(o.broker_order_id for o in run.broker.all_orders())
        if i in (1, 3):
            run.config.paths.halt_file.write_text("invented halt\n", encoding="utf-8")
        run.run_until(OFFSET * i + OFFSET / 2)
        if i in (1, 3):
            run.config.paths.halt_file.unlink()
    assert sorted(o.broker_order_id for o in run.broker.all_orders()) == orders      # no order from the report
    return run


@pytest.mark.parametrize("report, plain", [
    ("$QOIL: We closed our long at 71.39.", set()),                   # names neither lot: uncertain for both
    ("$QOIL: We closed our Jul 2026 long at 71.39.", {HELD}),         # names the July lot's month only
])
def test_r6_s1_one_clause_recorded_for_lots_in_two_months(tmp_path, report, plain):
    """S1, the reviewer's second variant: one report recorded for stated-closed lots held in two months."""
    run = _two_month_lots(tmp_path, report)
    try:
        assert sorted(e["detail"]["idea_id"] for e in run.store.events() if e["event"] == "EXIT_REPORT_RECORDED") \
            == [HELD, LOT2]
        details = {a["key"][len("EXIT_REPORTED_HELD:"):]: a["detail"] for a in run.store.alerts(open_only=True)
                   if a["key"].startswith("EXIT_REPORTED_HELD:")}
        assert sorted(details) == [HELD, LOT2]
        for idea_id, detail in details.items():
            assert ("an exit of this idea" in detail) is (idea_id in plain)
            assert ("an exit that may concern this idea" in detail) is (idea_id not in plain)
        if not plain:                      # July's idea was closed before June's: the June close came after
            assert AFTER_NOTE in details[HELD] and SHARED_NOTE in details[LOT2]
        else:
            assert "1 of them name only contract months other than this lot's" in details[LOT2]
            assert "of them" not in details[HELD]
    finally:
        run.close()


def test_r6_s1_unit_reasons_and_their_order():
    from tradingbot.runtime.service import exit_report_detail
    record = {"reports": ["9003:1:a1", "9004:1:a1", "9005:1:a1", "9006:1:a1", "9007:1:a1"],
              "unmatched": ["9003:1:a1", "9004:1:a1", "9005:1:a1", "9006:1:a1"],
              "idea": {"9003:1:a1": "9002:a1"}, "other": ["9004:1:a1"], "shared": ["9005:1:a1"]}
    text = exit_report_detail(_lot(contract=JUL), record, ("REACHES", None))
    assert "reported an exit of this idea, whose close it had stated, 5 time(s)" in text      # one is certain
    assert (f"; {IDEA_NOTE}; 1 of them name only contract months other than this lot's; "
            f"{UNMATCHED_NOTE.format(n=1)}; {SHARED_NOTE}; no order was sent") in text
    record["reports"].append("9008:1:a1")
    record["unmatched"].append("9008:1:a1")
    record["after"] = {"9008:1:a1": "9002:a1"}
    text = exit_report_detail(_lot(contract=JUL), record, ("REACHES", None))
    assert f"; {IDEA_NOTE}; {AFTER_NOTE}; 1 of them name only" in text and UNMATCHED_NOTE.format(n=1) in text
    record["unmatched"].append("9007:1:a1")
    record["shared"].append("9007:1:a1")
    text = exit_report_detail(_lot(contract=JUL), record, ("REACHES", None))
    assert "reported an exit that may concern this idea" in text and "2 of them were also recorded" in text


@pytest.mark.parametrize("clause, expected", [
    # Run C of round 6
    ("$QOIL: We closed our 20260819 long at 71.27.", "UNMATCHED"),            # a compact date
    ("$QOIL: We closed our Dec-26 long at 71.27.", "UNMATCHED"),
    ("$QOIL: We closed our 08/26 long at 71.27.", "UNMATCHED"),               # a month and a two-digit year
    ("$QOIL: We closed our 07/26 long at 71.27.", "UNMATCHED"),               # never OTHER for the lot's own
    ("$QOIL: We closed our Jul 2026 and 20260819 longs at 71.27.", "UNMATCHED"),
    ("$QOIL: We closed our long on Jul 4 2026 at 71.27.", "UNMATCHED"),
    # seen in the round-4 probe p16, pinned now (N6)
    ("$QOIL: We closed our Aug 2026/Sep 2026 spread at 71.27.", "OTHER"),
    ("$QOIL: We closed our QOFQ6/QOFU6 spread at 71.27.", "OTHER"),
    ("$QOIL: We closed our Aug/Sep spread at 71.27.", "UNMATCHED"),
    ("$QOIL: We closed our Jul 2026/Aug 2026 spread at 71.27.", "UNMATCHED"),
    ("$QOIL: We closed our 07/2026 and 08/2026 longs at 71.27.", "UNMATCHED"),
    # not months: a half, a price in 32nds
    ("$QOIL: We closed 1/2 of our long at 71.27.", "NONE"),
    ("$QOIL: We closed our long at 71 3/32.", "NONE"),
    # round 7 (N10): 16ths are not months; other two-digit fractions and 200000-209999 read as
    # month-shaped (conservative: the wording becomes conditional)
    ("$QOIL: We closed our long at 71 5/16.", "NONE"),
    ("$QOIL: We closed our long at 71 11/16.", "NONE"),
    ("$QOIL: We closed our long at 71 7/64.", "NONE"),
    ("$QOIL: We closed 1/10 of our long at 71.27.", "UNMATCHED"),
    ("$QOIL: We closed our long at 200150.", "UNMATCHED"),
])
def test_r6_month_forms(clause, expected):
    from tradingbot.runtime.service import _report_month
    assert _report_month(clause, JUL) == expected


# ----------------------------------------------------------------------------- review round 7

@pytest.mark.parametrize("report", [
    "Yesterday we closed our $QOIL long at 70.53.",               # a recap, no month
    "$QOIL: We closed our long at 70.53.",                        # a fresh past-tense announcement
])
def test_r7_s3_a_report_after_the_close_of_another_idea_is_worded_as_uncertain(report):
    """S3: the publisher's June idea is closed by a current close first (held: its contract), then the
    report comes. It refers to no idea (none is open), but it most plausibly concerns the June idea,
    closed after the July idea; the July lot's alert says it may concern this idea and names June."""
    on = run_sequence([{"text": QOIL_CLOSE, "halt": True}, JUNE_OPEN, QOIL_CLOSE, report], follow=True,
                      context="long_qoil", alerts=True)
    assert any(e.startswith("9002:a1 LONG closed") for e in on[3]["publisher"])       # June closed at step 3
    assert on[4]["reading"] == ["RETROSPECTIVE/CLOSE"] and _statuses(on[4]) == [("CLOSE", "RECONCILE")]
    assert on[4]["orders"] == [] and on[4]["open_orders"] == on[3]["open_orders"] and on[4]["stop_changes"] == []
    assert _open(on[4], KIND) == [f"{KEY} {KIND} n=1"] and len(on[4]["report_events"]) == 1
    [message] = on[4]["notified_text"]
    for text in (message, on[4]["alert_details"][KEY]):
        assert "an exit that may concern this idea" in text and "an exit of this idea" not in text
        assert AFTER_NOTE in text


def test_r7_s3_stock_a_recap_after_the_refused_close_of_the_reopened_idea():
    """The stock variant. The publisher's book: 9000:a1 closed (step 1, the bot's close halted), 9002:a1
    reopened (step 2, held by the reopening rule) and closed by a current close (step 3; its trade action
    went to the lot 9000:a1 and the gateway refused it for the spread). The recap at step 4 most
    plausibly reports 9002:a1's close, the publisher's last one, so the plain "an exit of this idea" would
    not be true for 9000:a1: the text says it may concern it and names 9002:a1. A current exit there
    still acts on this lot."""
    on = run_sequence([HALTED_CLOSE, REOPEN, {"text": CLOSE, "bid": "87.50", "ask": "90.00"}, RECAP],
                      follow=True, alerts=True)
    assert on[3]["reading"] == ["CLOSE/CLOSE P:9002:a1"] and on[3]["targets"] == [f"CLOSE->{HELD}"]
    assert _statuses(on[3]) == [("CLOSE", "BLOCK")] and on[3]["orders"] == []
    assert on[4]["reading"] == ["RETROSPECTIVE/CLOSE"] and on[4]["orders"] == []
    assert on[4]["open_orders"] == on[3]["open_orders"]
    detail = on[4]["alert_details"][KEY]
    assert "an exit that may concern this idea" in detail and AFTER_NOTE in detail
    assert "acts on this lot through the gateway's usual checks" in detail


def test_r7_s3_a_report_after_only_the_lots_own_close_stays_plain():
    """The control: no other idea was closed after the lot's idea; the report is of this idea."""
    for posts, context in (([HALTED_CLOSE, RECAP], "long"),
                           ([{"text": QOIL_CLOSE, "halt": True}, "Yesterday we closed our $QOIL long at 70.53."],
                            "long_qoil")):
        on = run_sequence(posts, follow=True, context=context, alerts=True)
        detail = on[2]["alert_details"][KEY]
        assert "the publisher reported an exit of this idea" in detail and "of them" not in detail


def test_r7_n7_a_retry_after_a_failure_keeps_the_report_uncertain(tmp_path):
    """N7 (not fixed: the book is not reloaded after a failed post). The stop-triggered report of the
    June idea fails once after the interpreter advanced its book; on the retry the clause refers to no
    idea any more, and the report is recorded once, still worded as uncertain: it came after June's
    close (stated by the failed post itself)."""
    from confirmed_position_harness import OFFSET, RecordingNotifier, SequenceRun
    texts = [OPENERS["long_qoil"], QOIL_CLOSE, JUNE_OPEN, "We were stopped out of our $QOIL long at 68.93."]
    run = SequenceRun(tmp_path, texts, follow=True, qoil=True, notifier=RecordingNotifier())
    try:
        for i in range(len(texts)):
            if i == 3:
                _once(run.service.interpreter, "reported_held_lots")
            if i == 1:
                run.config.paths.halt_file.write_text("invented halt\n", encoding="utf-8")
            run.run_until(OFFSET * i + OFFSET / 2)
            if i == 1:
                run.config.paths.halt_file.unlink()
        run.run_until(400)
        assert [e["event"] for e in run.store.events() if e["event"] == "POST_PROCESSING_FAILED"]
        assert len(_rows(run)) == 1 and _exit_alerts(run) == [(KEY, True, 1)]
        [detail] = [a["detail"] for a in run.store.alerts(open_only=True) if a["key"] == KEY]
        assert "an exit that may concern this idea" in detail and AFTER_NOTE in detail
    finally:
        run.close()


def test_r7_s3_unit_the_idea_closed_since_is_the_latest_strictly_later_one_on_the_same_asset_and_side():
    from types import SimpleNamespace

    from tradingbot.runtime.service import RuntimeService
    from tradingbot.tkl_interpreter import IdeaView, PointInTimeContext

    def idea(idea_id, closed_min, asset="QOIL", side=PositionSide.LONG):
        return IdeaView(idea_id=idea_id, source_id=idea_id.split(":")[0], asset=asset, side=side,
                        opened_at=T0, closed_at=None if closed_min is None else T0 + timedelta(minutes=closed_min))
    ideas = [idea("7000:a1", 10),                                   # the lot's idea, closed at +10
             idea("7001:a1", 5),                                     # closed before it
             idea("7002:a1", 10),                                    # closed at the same time
             idea("7003:a1", 20), idea("7004:a1", 30),               # closed since: the latest is 7004
             idea("7005:a1", 50),                                    # closed after the report
             idea("7006:a1", 40, side=PositionSide.SHORT),           # the other side
             idea("7007:a1", 40, asset="QGAS"),                      # another asset
             idea("7008:a1", None)]                                  # still open
    fake = SimpleNamespace(interpreter=SimpleNamespace(context=PointInTimeContext(
        ideas={i.idea_id: i for i in ideas})))
    at = T0 + timedelta(minutes=45)
    assert RuntimeService._closed_after(fake, "7000:a1", at) == "7004:a1"
    assert RuntimeService._closed_after(fake, "7000:a1", T0 + timedelta(minutes=25)) == "7003:a1"
    assert RuntimeService._closed_after(fake, "7000:a1", T0 + timedelta(minutes=15)) is None
    assert RuntimeService._closed_after(fake, "7004:a1", at) is None             # nothing closed since
    assert RuntimeService._closed_after(fake, "7008:a1", at) is None             # not closed
    assert RuntimeService._closed_after(fake, "9999:a1", at) is None             # not in the book
