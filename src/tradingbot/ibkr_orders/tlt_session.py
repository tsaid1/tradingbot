"""The repeatable one-share TLT paper session (session type ``paper-tlt-session``). CONNECTS to
TWS and PLACES PAPER ORDERS; NOT authorized: the owner merges, and approves each session (its
date, its pinned commit, its probes in order). docs/IBKR_PAPER_ORDERS.md, "The repeatable TLT
session".

One session per New York trading day, with its own journal, evidence and order-reference prefix
named by its date (``caps.daily_caps``; the order session dates itself by its own clock). Its plan
(the date and the probes in order, from the fixed menu of ``tlt_plan.PROBES``) is sealed into the
journal's header when the journal is created, before anything connects; every command names the
same plan or is refused. Each command runs ONE step and stops, writing one evidence file:

    session-refusal   Read-Only API ON: order mode must refuse (repeatable until it passes)
    session-lookups   reads only: TLT 0, no working order of any client, a LIVE quote
    P1 .. P9          the next probe of the plan (P8 runs inside P7; P4, last, reads again an
                      hour later with the same command)
    abort             cancels this client's working orders by id, re-reading first

THE HALT RULE: the first unknown outcome, missing acknowledgement, unconfirmed cancel, unexpected
fill or position disagreement ENDS THE SESSION (no further probe runs that day): nothing is
re-sent, nothing is cancelled beyond the probe's own rule, and the message, built from fresh
reads, tells the owner what to do in TWS FIRST. Every other ending must read flat with nothing of
this client working, or it is a halt too. Every way out of a probe, an exception or an
interruption included, goes through ``_Run.escaped``.
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from tradingbot.execution.broker import OrderStatus
from tradingbot.ibkr.errors import ReadOnlyViolation
from tradingbot.ibkr.redact import redact_accounts
from tradingbot.ibkr_orders import experiment as X
from tradingbot.ibkr_orders import tlt_plan as TP
from tradingbot.ibkr_orders.caps import daily_caps
from tradingbot.ibkr_orders.config import PaperOrderConfig, load_order_config
from tradingbot.ibkr_orders.counter import JOURNAL_DIR, CounterError, SubmissionCounter
from tradingbot.ibkr_orders.mapping import FINAL_STATUSES
from tradingbot.ibkr_orders.records import (
    AmendRejected,
    OrderModeSettingRefused,
    OrderOutcomeUnknown,
    OrderRefused,
    OrderSpec,
    PartialBracket,
)

StepRefused = X.StageRefused  # refused before connecting: nothing was sent

# --- the probes' numbers (code constants) -------------------------------------------------------
QUOTE_MAX_AGE_SECONDS = 3  # a LIVE quote, both sides at most this old (as paper-test-2's stage 4)
CHILD_OBSERVE_SECONDS = 5.0  # P1: after the parent's confirmed cancel, before the child is touched
P5_ORDERS = 3  # P5: three unfillable orders, one after the other
P5_SECOND_READ_SECONDS = 1.0  # P5: the second read-back, this long after the order's send
RECONNECT_PAUSE_SECONDS = 2.0  # P3 / P9: between the disconnect and the new session
HOLD_SECONDS = 30.0  # P7: the share held with its stop before the stop is moved
FIRE_WAIT_SECONDS = 20.0  # P7: the moved stop must fire within this, from the amendment's frame
P8_INTERVAL_SECONDS = 5.0  # P8: one position read every 5 s of the hold
P8_READS = 6  # P8: at 0, 5, 10, 15, 20 and 25 s of the 30 s hold
P8_TOLERANCE_SECONDS = 1.0  # P8: each read issued within this of its schedule
CANCEL_ANSWER_WAIT_SECONDS = 5.0  # P9: every answer to a cancel collected over this window
P9_READS = 2  # P9: the three reads at once and again after X.READ_BACK_WAIT_SECONDS, per cancel
WATCH_SECONDS = 0.05  # how often a wait looks at the fills
WORKING_TEXT = ("PreSubmitted", "Submitted")
# the owner's words at the terminal (P2, P6): exactly these, anything else ends the step
WORD_UNCHECKED, WORD_PLACED, WORD_CANCELLED = "UNCHECKED", "PLACED", "CANCELLED"
P4_SECOND = "P4-second-read"
ACK_SECONDS = 5.0  # the order session's acknowledgement wait (PaperOrderSession ack_timeout)
CANCEL_SECONDS = 3.0  # the order session's cancel wait (PaperOrderSession cancel_wait)


def _p7_fallback_seconds() -> float:
    """The longest P7's fallback runs (every wait at its bound): its quote, the stop's cancel
    and its confirming reads, the close's acknowledgement and its work, its cancel and reads,
    the stop placed again and its confirmation."""
    confirm = CANCEL_SECONDS + X.STAGE2_CONFIRM_READS * X.READ_BACK_WAIT_SECONDS
    return (X.QUOTE_RETRY_SECONDS + confirm + ACK_SECONDS + X.CLOSE_WAIT_SECONDS + confirm
            + ACK_SECONDS + X.PROTECTION_SETTLE_SECONDS)


def _p7_worst_hold_seconds() -> float:
    """The longest a share can be held by P7's own steps, from the entry's fill to the end of
    the fallback, for the 5-minute rule: the protection, the hold, the protection again, the
    move's quote and acknowledgement, the fire window, then the fallback."""
    return (2 * X.PROTECTION_SETTLE_SECONDS + HOLD_SECONDS + X.QUOTE_RETRY_SECONDS
            + ACK_SECONDS + FIRE_WAIT_SECONDS + _p7_fallback_seconds())


# Every result a step can report other than a pass (each "<RESULT>: <cause>. Now: ...").
ENDINGS = frozenset({
    "SESSION_REFUSAL_FAILED", "SESSION_LOOKUPS_NOT_FLAT", "SESSION_LOOKUPS_QUOTE_NOT_USABLE",
    "SESSION_LOOKUPS_FAILED", "SESSION_REFUSAL_INTERRUPTED", "SESSION_LOOKUPS_INTERRUPTED",
    "ABORT_INTERRUPTED",
    *(f"P{n}_{x}" for n in (1, 2, 3, 5, 7, 9) for x in (
        "NO_USABLE_QUOTE", "REFUSED", "TOO_LATE", "PRECAUTIONS_UNCHECKED", "ACK_UNKNOWN",
        "REJECTED", "UNEXPECTED_FILL", "CANCEL_NOT_CONFIRMED_BY_READ", "ACK_NOT_BY_CALLBACK",
        "INTERRUPTED", "NOT_FLAT_AT_END", "FAILED")),
    *(f"P{n}_{x}" for n in (4, 6) for x in ("INTERRUPTED", "NOT_FLAT_AT_END", "FAILED")),
    "P6_NO_USABLE_QUOTE", "P6_TOO_LATE",
    "P1_PARTIAL_BRACKET_PARENT_CANCEL_REQUESTED", "P1_PARENT_NOT_CONFIRMED_CANCELLED",
    "P2_OWNER_DID_NOT_CONFIRM", "P2_PRECAUTIONS_NOT_UNCHECKED_AS_READ",
    "P3_ORDER_NOT_FOUND_AFTER_RECONNECT", "P3_NOT_OWN_AFTER_RECONNECT",
    "P3_NOT_WORKING_AFTER_RECONNECT",
    "P4_FIRST_READ_INCOMPLETE", "P4_SECOND_READ_INCOMPLETE", "P4_NOT_FLAT",
    "P6_NOT_PLACED", "P6_NOT_SEEN", "P6_MANUAL_ORDER_STILL_WORKING", "P6_NOT_FLAT",
    "P7_PARTIAL_BRACKET_PARENT_CANCEL_REQUESTED", "P7_ENTRY_NOT_FILLED",
    "P7_ENTRY_NOT_CONFIRMED_CANCELLED", "P7_PROTECTION_UNCONFIRMED", "P7_PROTECTION_LOST",
    "P7_POSITION_DISAGREEMENT", "P7_HOLD_LIMIT", "P7_MOVE_NO_QUOTE", "P7_MOVE_REJECTED",
    "P7_MOVE_REFUSED", "P7_MOVE_OUTCOME_UNKNOWN", "P7_STOP_DID_NOT_FIRE", "P7_CLOSE_NO_QUOTE",
    "P7_STOP_CANCEL_NOT_CONFIRMED", "P7_CLOSE_REFUSED", "P7_CLOSE_REJECTED",
    "P7_CLOSE_OUTCOME_UNKNOWN", "P7_CLOSE_NOT_FILLED", "P7_PROTECTION_NOT_RESTORED",
    "P7_SELL_NOT_CONFIRMED_CANCELLED", "P7_NOT_CLEAN",
    "P9_RECORD_INCOMPLETE",
    "ABORT_STOP_LEFT_WORKING", "ABORT_NOT_FLAT_NO_STOP", "ABORT_SHORT_POSITION",
    "ABORT_ORDERS_NOT_READ"})


# --- where a session lives ----------------------------------------------------------------------
def session_name(cfg: PaperOrderConfig, day: date) -> str:
    return daily_caps(cfg.experiment, day).name


def evidence_dir(cfg: PaperOrderConfig, day: date) -> Path:
    return cfg.state_dir / JOURNAL_DIR / f"{session_name(cfg, day)}.evidence"


def evidence_path(cfg: PaperOrderConfig, day: date, step: str) -> Path:
    return evidence_dir(cfg, day) / f"{step}.json"


def today_new_york() -> date:
    return TP.new_york_date(X._wall_clock())


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _journal(cfg: PaperOrderConfig, day: date) -> tuple[dict | None, int | None, str]:
    """(the sealed plan, the used count, why unknown), read locally: no socket."""
    c = SubmissionCounter(cfg.state_dir, daily_caps(cfg.experiment, day),
                          cfg.connection.masked_account())
    try:
        c.open()
    except CounterError as exc:
        return None, None, str(exc)
    try:
        return c.plan, c.used, ""
    finally:
        c.close()


def _require_plan(cfg: PaperOrderConfig, day: date, plan: tuple[str, ...]) -> int:
    """The command's plan is the one sealed into TODAY's journal. Returns the used count."""
    if not cfg.experiment.daily:
        raise StepRefused(f"{cfg.experiment.name} is an experiment, not the repeatable session "
                          "type: its own stage names apply")
    today = today_new_york()
    if day != today:
        raise StepRefused(f"the session date {day} is not today's New York date {today}: a "
                          "session runs only on its own date, and another day's journal never "
                          "counts for today")
    sealed, used, why = _journal(cfg, day)
    if sealed is None or used is None:
        why = why or "no plan in its header"
        raise StepRefused(f"no usable journal for the session of {day} ({why}): create it once "
                          "with scripts/ibkr_paper_init_journal.py --session-date ... --probes "
                          "...")
    want = TP.plan_header(day, plan)
    if sealed != want:
        raise StepRefused(f"the plan {list(plan)} is not the one sealed into the session's "
                          f"journal ({sealed.get('probes')} for {sealed.get('session_date')}): a "
                          "session's plan cannot change")
    return used


# --- the order of the steps ---------------------------------------------------------------------
def _done(ev: dict | None) -> bool:
    return ev is not None and not ev.get("retryable")


def session_status(cfg: PaperOrderConfig, day: date, plan: tuple[str, ...]) -> dict:
    """What the evidence of the session shows (local reads only)."""
    d = evidence_dir(cfg, day)
    names = [*TP.SESSION_CHECKS, *plan, P4_SECOND, "abort"]
    evs = {n: _read_json(evidence_path(cfg, day, n)) for n in names}
    running = sorted(p.name[:-len(".running")] for p in d.glob("*.running")) if d.is_dir() else []
    halted = sorted(n for n, e in evs.items() if e is not None and e.get("halt"))
    return {"evidence": evs, "running": running, "halted": halted,
            "ended": bool(running or halted)}


def _check_step(cfg: PaperOrderConfig, day: date, plan: tuple[str, ...], step: str) -> str:
    """Refuses (``StepRefused``, before connecting) every step the session may not run now.
    Returns the step's evidence name (``P4-second-read`` for P4's second read)."""
    st = session_status(cfg, day, plan)
    evs = st["evidence"]
    if st["running"]:
        raise StepRefused(f"{st['running']} started and wrote no evidence: the session of {day} "
                          "is ENDED; reconcile by hand in TWS (the Emergency stop section)")
    if st["halted"]:
        raise StepRefused(f"the session of {day} is ENDED by a halt in {st['halted']}: no further "
                          "step runs today")
    if step == TP.SESSION_REFUSAL:
        if (evs[step] or {}).get("passed"):
            raise StepRefused(f"{step} has already passed")
        return step
    if not (evs[TP.SESSION_REFUSAL] or {}).get("passed"):
        raise StepRefused(f"{step} needs {TP.SESSION_REFUSAL} to have passed")
    if step == TP.SESSION_LOOKUPS:
        if (evs[step] or {}).get("passed"):
            raise StepRefused(f"{step} has already passed")
        return step
    if not (evs[TP.SESSION_LOOKUPS] or {}).get("passed"):
        raise StepRefused(f"{step} needs {TP.SESSION_LOOKUPS} to have passed")
    if step not in TP.PROBES:
        raise StepRefused(f"{step!r} is not a step of this session type")
    if step not in plan:
        raise StepRefused(f"{step} is not named in this session's plan {list(plan)}: a probe "
                          "not named is not run")
    if TP.PROBES[step].inside:
        raise StepRefused(f"{step} runs inside {TP.PROBES[step].inside}, never by itself")
    if step == "P4" and _done(evs["P4"]):
        if _done(evs[P4_SECOND]):
            raise StepRefused("P4 has made both its reads")
        first = evs["P4"].get("p4_read_at")
        try:
            waited = (X._wall_clock() - datetime.fromisoformat(first)).total_seconds()
        except (TypeError, ValueError):
            waited = -1.0
        if waited < TP.P4_SECOND_READ_AFTER_SECONDS:
            raise StepRefused(f"P4's second read is due {TP.P4_SECOND_READ_AFTER_SECONDS:.0f} s "
                              f"after its first ({first}); waited {waited:.0f} s")
        return P4_SECOND
    if _done(evs[step]):
        raise StepRefused(f"{step} has already run: each probe runs at most once")
    for p in plan[:plan.index(step)]:
        if not _done(evs[p]) and not TP.PROBES[p].inside:
            raise StepRefused(f"{step} comes after {p} in the plan, and {p} has not run")
    now = X._wall_clock().astimezone(TP.NEW_YORK)
    h, m = TP.LATEST_START_NEW_YORK
    if (now.hour, now.minute) >= (h, m):
        raise StepRefused(f"no probe starts at or after {h:02d}:{m:02d} New York (now "
                          f"{now:%H:%M})")
    fh, fm = TP.FLAT_BY_NEW_YORK
    flat_by = now.replace(hour=fh, minute=fm, second=0, microsecond=0)
    if (flat_by - now).total_seconds() < TP.PROBES[step].longest_seconds:
        raise StepRefused(f"{step} could run {TP.PROBES[step].longest_seconds} s, past "
                          f"{fh:02d}:{fm:02d} New York, by which the account is flat")
    return step


# --- reads --------------------------------------------------------------------------------------
def _exec_row(e) -> dict:
    """An execution WITH its price and reference."""
    return {"order_id": e.order_id, "order_ref": e.order_ref, "experiment_prefix": e.experiment,
            "client_id": e.client_id, "perm_id_present": e.perm_id > 0, "side": e.side,
            "shares": str(e.shares), "price": str(e.price), "time": e.time,
            "exec_id": e.exec_id}


def _lookups(s) -> dict:
    return {
        "open_orders": X._lookup("open_orders", s.open_orders, X._row),
        "executions": X._lookup("executions", s.executions, _exec_row),
        "completed_orders": X._lookup("completed_orders", s.completed_orders, X._row),
        "positions": X._lookup("positions", s.positions, lambda r: {
            "con_id": r.con_id, "symbol": r.symbol, "quantity": str(r.quantity)}),
    }


def _tlt_quote(s, stop=None) -> tuple[object | None, list[dict]]:
    """READS ONLY, bounded by ``X.QUOTE_RETRY_SECONDS``: the first read that is LIVE (type 1),
    two-sided (bid not above ask), each side at most ``QUOTE_MAX_AGE_SECONDS`` old. ``stop``:
    looked at before every read; when it returns something the reads end with no quote."""
    reads: list[dict] = []
    deadline = time.monotonic() + X.QUOTE_RETRY_SECONDS
    while True:
        hit = stop() if stop is not None else None
        if hit:
            reads.append({"usable": False, "stopped_by": f"order {hit} reported a fill"})
            return None, reads
        mq = None
        try:
            mq, rec = s.market_quote()
            now = s._now()
            ages = [None if at is None else round((now - at).total_seconds(), 3)
                    for at in (mq.bid_at, mq.ask_at)]
            ok = (mq.live and mq.bid is not None and mq.ask is not None and mq.bid > 0
                  and mq.ask > 0 and mq.bid <= mq.ask
                  and all(a is not None and 0 <= a <= QUOTE_MAX_AGE_SECONDS for a in ages))
            rec = {**rec, "bid_age_seconds": ages[0], "ask_age_seconds": ages[1], "usable": ok}
        except Exception as exc:  # noqa: BLE001 - evidence: the read failed, nothing was sent
            ok, rec = False, {"usable": False,
                              "error": redact_accounts(f"{type(exc).__name__}: {exc}")}
        reads.append(rec)
        if ok or time.monotonic() >= deadline:
            return (mq if ok else None), reads
        time.sleep(X.POLL_SECONDS)


def _filled(s, oid: int) -> Decimal:
    if not oid:
        return Decimal(0)
    with s._cond:
        t = s._tracks.get(oid)
        by_status = t.filled if t is not None else Decimal(0)
        by_exec = sum((e.shares for e in s._execs.values()
                       if e.order_id == oid and e.client_id == s._cfg.client_id), Decimal(0))
    return max(by_status, by_exec)


def _status(s, oid: int):
    with s._cond:
        t = s._tracks.get(oid)
        return None if t is None else t.status


def _until(pred, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if pred():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(WATCH_SECONDS)


def _sent_mono(s, oid: int) -> float | None:
    with s._cond:
        return next((e["mono"] for e in reversed(s.order_events)
                     if e["order_id"] == oid and e["event"] == "SENT_PLACE"), None)


def _cancelled_confirmed(s, oids) -> tuple[bool, dict, dict]:
    """READS ONLY, up to ``X.STAGE2_CONFIRM_READS`` reads: every order gone from the broker's open
    orders and Cancelled in its completed orders."""
    after: dict = {}
    as_read: dict = {}
    for _ in range(X.STAGE2_CONFIRM_READS):
        time.sleep(X.READ_BACK_WAIT_SECONDS)
        after = _lookups(s)
        as_read = X._orders_as_read(after, tuple(oids))
        if all(X._confirmed_cancelled(r) for r in as_read.values()):
            return True, after, as_read
    return False, after, as_read


def _frames(s) -> list[dict]:
    """Every order frame this session sent (PLACE_ORDER, CANCEL_ORDER), with its time."""
    with s._cond:
        return [{k: v for k, v in e.items() if k != "mono"} for e in s.order_events
                if e["event"] in ("SENT_PLACE", "SENT_CANCEL")]


def _position_ok(state: dict, held: str) -> bool:
    return bool(state.get("agree")) and state.get("held") == held


def _flat_clear(state: dict) -> bool:
    return _position_ok(state, "0") and state.get("own_working") == 0


# --- what the owner does (TLT; the independent review's B4: no step adds delay) ----------------
TWS_FIRST = (
    "This script sends nothing more. In the TWS window, FIRST: (1) if a TLT SELL of this session "
    "(its stop or a closing limit) shows Filled while another TLT SELL of this session still "
    "shows working, cancel that other one at once: it would sell a share that is no longer held. "
    "(2) While a TLT closing limit of this session shows working or PendingCancel, do not sell by "
    "hand; wait until it shows Cancelled or Filled. (3) Look at the TLT position there. If it "
    "shows 0: cancel at once every TLT order of this session still working there, and do not "
    "sell. Only if it shows 1: sell 1 there with a limit at the bid (lower it a tick at a time "
    "until it fills); the moment your sale shows Filled, cancel this session's TLT stop in the "
    "TWS window at once (it would sell a share you no longer hold); if the stop shows Filled "
    "while your sale still rests, cancel your sale at once. If it shows -1 (for any reason): "
    "cancel every working TLT order of this session there, then buy 1 with a limit at the ask "
    "(raise it a tick at a time until it fills). (4) Only afterwards, to check, run abort: it "
    "re-reads and never cancels a stop while a share is held. The session is ENDED: no further "
    "probe runs today.")
CONFIRM_FLAT = ("Nothing to do in TWS; confirm there that TLT is 0 and no TLT order of this "
                "session is working.")


def _halt_text(result: str, what: str, state: dict) -> str:
    head, orders, _ = X._state_text(state) if state else (
        "the reads could not be made: do not sell on this script's numbers. ", "", None)
    return f"{result}: {what}. Now: {head}{orders}{TWS_FIRST}"


def _ending_text(result: str, what: str, state: dict) -> str:
    """Only for an ending that READ flat with nothing of this client working (``_Run.end``)."""
    head, _, _ = X._state_text(state)
    return f"{result}: {what}. Now: {head}Nothing of this client is working. {CONFIRM_FLAT}"


def _ask(prompt: str) -> str:
    """The owner's word at the terminal (P2, P6). End of input reads as no word."""
    print(prompt, flush=True)
    try:
        return input().strip()
    except EOFError:
        return ""


# --- one probe's run ----------------------------------------------------------------------------
class ProbeBudgetExceeded(RuntimeError):
    """A probe asked to send more than its own worst case: a defect of this code; nothing sent."""


class _Run:
    """One step's run: its sessions (P3 and P9 open two), its submission budget, its evidence.
    ``end`` is every ending; ``escaped`` every way out by an exception or an interruption."""

    def __init__(self, cfg: PaperOrderConfig, day: date, plan: tuple[str, ...], step: str,
                 ev: dict) -> None:
        self.cfg, self.day, self.plan, self.step, self.ev = cfg, day, plan, step, ev
        self.probe = ("P4" if step == P4_SECOND else step if step in TP.PROBES
                      else step.upper().replace("-", "_"))  # SESSION_REFUSAL, ..., ABORT
        self.worst = TP.PROBES[self.probe].worst_case if self.probe in TP.PROBES else 0
        self.s = None
        self.sessions: list = []
        self.closed: set[int] = set()
        self.start_count: int | None = None
        self.owner_acted = False  # P6: the owner placed an order by hand
        self.secure = None  # P7: the hazard handling an escape runs first (sells of a sold share)
        self.memory_hazard = None  # P7: the same hazard named from memory when no read works
        ev.setdefault("config_reads", [])

    # --- sessions ---
    def connect(self):
        s = X.PaperOrderSession(self.cfg)
        s.stop_read_strict = True  # a stop counts as working only from the broker's answer
        self.sessions.append(s)
        s.connect()  # a session that fails to connect is never read from (it sent nothing)
        self.s = s
        self.ev["config_reads"].append({
            "read_only_settings": s.read_only_settings, "precautions": s.api_precautions,
            "api_settings": s.api_settings_read})
        if self.start_count is None:
            self.start_count = s.submissions_used
        return s

    def _collect(self, s) -> None:
        """A session's diagnostics and order frames into the evidence, once."""
        if id(s) in self.closed:
            return
        self.closed.add(id(s))
        holder: dict = {}
        X._diagnose(s, holder)
        self.ev.setdefault("sessions", []).append(holder.get("session_diagnostics"))
        self.ev["session_diagnostics"] = holder.get("session_diagnostics")
        self.ev.setdefault("frames", []).extend(_frames(s))

    def disconnect(self, s) -> None:
        """P3 / P9: the first session ends before the reconnect."""
        try:
            self._collect(s)
        finally:
            s.disconnect()
            if self.s is s:
                self.s = None

    def before_orders(self, s, *, precautions: bool = True) -> str | None:
        """After connecting, before the first order of the probe: the count known and within the
        probe's budget, today's liquid hours long enough, and (every order probe but P2) the
        precaution box not read UNCHECKED. Returns the retryable ending's text, or None."""
        used = s.submissions_used
        if used is None:
            return f"the submission count is unknown ({s.count_problem}); nothing was sent"
        if used + self.worst > s.caps.max_submissions:
            return (f"{used} of {s.caps.max_submissions} submissions used: no room for "
                    f"{self.probe}'s worst case {self.worst}; nothing was sent")
        try:
            X._check_time_to_close(s.contract, self.probe, X._wall_clock(),
                                   TP.PROBES[self.probe].longest_seconds)
        except StepRefused as exc:
            self.ev["too_late"] = str(exc)
            return str(exc) + "; nothing was sent"
        if precautions and (s.api_precautions or {}).get("bypassOrderPrecautions") is False:
            self.ev["precautions_unchecked"] = True
            return ("TWS reports 'Bypass Order Precautions for API orders' UNCHECKED (only P2 "
                    "runs so); check it in TWS; nothing was sent")
        return None

    def _budget(self, n: int) -> None:
        used = self.s.submissions_used
        if self.start_count is None or used is None or used + n > self.start_count + self.worst:
            raise ProbeBudgetExceeded(f"{self.probe} would send {n} more with {used} used, "
                                      f"beyond its worst case {self.worst} from "
                                      f"{self.start_count}")

    def place(self, specs):
        self._budget(len(specs))
        return self.s.place(specs)

    def modify(self, oid: int, **kw):
        self._budget(1)
        return self.s.modify(oid, **kw)

    # --- endings ---
    def end(self, result: str, what: str, *, verdict: str, halt: bool = False,
            retryable: bool = False, passed: bool = False, proof: dict | None = None,
            reads: bool = True) -> None:
        """Every ending. The reads first (retried until the position read and the own fills
        agree); an ending that is not a halt must read FLAT with nothing of this client working,
        else it is turned into a halt (``<PROBE>_NOT_FLAT_AT_END``)."""
        ev, s = self.ev, self.s
        state: dict = {}
        if reads and s is not None:
            state = X._position_state(s)
            ev["lookups_after"] = after = _lookups(s)
            ev["executions"] = after["executions"].get("rows")
            ev["submissions_used"] = s.submissions_used
        ev["state"] = state
        if reads and not halt and not _flat_clear(state):
            what += ("; BUT the reads do not show the account flat with nothing of this client "
                     "working")
            result, halt, passed, retryable = f"{self.probe}_NOT_FLAT_AT_END", True, False, False
            verdict = "FAILED" if verdict == "SHOWN" else verdict
        ev.update(result=result, verdict=verdict, passed=passed, halt=halt, retryable=retryable,
                  proof=proof if proof is not None else ev.get("proof", {}))
        if passed:
            ev.pop("why_failed", None)
        else:
            ev["why_failed"] = (_halt_text if halt else _ending_text)(result, what, state) \
                if (state or halt) else f"{result}: {what}."

    def retry(self, result: str, what: str, *, reads: bool = True) -> None:
        """Nothing was sent: the probe may run again (it stays the next one)."""
        self.end(result, what + f"; {self.probe} may run again", verdict="NOT SHOWN",
                 retryable=True, reads=reads)

    def escaped(self, exc: BaseException) -> None:
        """ANY exception out of the probe (an order, a read, a wait, an interruption): the
        probe's hazard handling first (P7: a SELL of a share that is gone, cancelled and
        confirmed, else a halt naming it), then a HALT whose message is built from fresh reads.
        Sends nothing else. When the reads fail too, the message names, from memory, every order
        this probe sent and its last known status."""
        ev = self.ev
        text = redact_accounts(f"{type(exc).__name__}: {exc}")
        ev["escaped"] = {"error": text, "at": datetime.now(UTC).isoformat(timespec="microseconds")}
        try:
            if self.secure is not None and self.secure(ev["escaped"]):
                return  # the hazard handling ended the probe with its own halt
            s = self.s if self.s is not None and not self.s.poisoned else None
            frames = sum(getattr(x, "order_frames_sent", 0) for x in self.sessions)
            counts = {getattr(x, "submissions_used", None) for x in self.sessions}
            ev["escaped"]["order_frames_sent"] = frames
            if (frames == 0 and not self.owner_acted
                    and counts <= {self.start_count, None}):
                # nothing of this step reached the wire (no order, no cancel), nothing was
                # journaled (a frame refused at the wire is journaled first: that is a halt) and
                # the owner placed nothing by hand: no outcome is unknown; the step may run again
                # (the reads, when they can be made, must still show the account flat)
                self.end(f"{self.probe}_INTERRUPTED", f"an unexpected error ended {self.step} "
                         f"({text}) before any order frame; nothing was sent",
                         verdict="NOT SHOWN", retryable=True, reads=s is not None)
                return
            if s is None:
                self.s = None
                self.end(f"{self.probe}_INTERRUPTED", f"an unexpected error ended {self.step} "
                         f"({text}) with no connected session to read from; nothing was "
                         "re-sent", verdict="FAILED", halt=True, reads=False)
                ev["why_failed"] += self._from_memory()
                return
            self.end(f"{self.probe}_INTERRUPTED", f"an unexpected error ended {self.step} "
                     f"({text}); nothing was re-sent", verdict="FAILED", halt=True)
        except BaseException as again:  # noqa: BLE001 - the reads failed too: memory only
            why = redact_accounts(f"{type(again).__name__}: {again}")
            ev["escaped"]["handler_error"] = why
            ev.update(passed=False, halt=True, retryable=False, verdict="FAILED",
                      result=f"{self.probe}_INTERRUPTED",
                      why_failed=_halt_text(f"{self.probe}_INTERRUPTED",
                                            f"an unexpected error ended {self.step} ({text}) and "
                                            f"the reads after it failed too ({why}); nothing was "
                                            "re-sent", {}) + self._from_memory())

    def _from_memory(self) -> str:
        """No I/O: every order this probe's sessions sent, with its last known status."""
        rows = []
        for s in self.sessions:
            try:
                with s._cond:
                    for t in s._tracks.values():
                        if t.own and t.proposed is not None:
                            p = t.proposed
                            px = p.limit_price if p.order_type == "LMT" else p.stop_price
                            rows.append(f"order {t.order_id} ({p.order_ref}: {p.action} "
                                        f"{p.quantity} TLT {p.order_type} {px}) last known "
                                        f"{t.status.value if t.status else 'unknown'}"
                                        f", filled {t.filled}")
            except Exception:  # noqa: BLE001, S112 - memory only, best effort
                continue
        if not rows:
            return " This probe had sent no order."
        hazard = ""
        if self.memory_hazard is not None:
            try:
                hazard = self.memory_hazard()
            except Exception:  # noqa: BLE001 - memory only, best effort
                hazard = ""
        return (hazard + " Orders this probe sent, as last known (no read was possible): "
                + "; ".join(rows) + ". CANCEL ANY OF THEM YOU SEE WORKING IN THE TWS WINDOW AT "
                "ONCE, after step (1).")

    def interrupted(self, exc: BaseException) -> None:
        """An interruption (Ctrl-C, ``SystemExit``) after ``escaped``: the message printed NOW;
        the runner writes the evidence before the interruption propagates."""
        self.ev["error"] = redact_accounts(f"{type(exc).__name__}: {exc}")
        self.ev["interrupted"] = type(exc).__name__
        try:
            print(f"{self.step}: HALTED - {self.ev.get('why_failed')} - {self.ev['error']}",
                  file=sys.stderr, flush=True)
        except Exception:  # noqa: BLE001, S110 - no terminal: the evidence holds the message
            pass

    def close(self) -> None:
        for s in self.sessions:
            try:
                self._collect(s)
            except Exception as exc:  # noqa: BLE001 - evidence only
                self.ev.setdefault("close_errors", []).append(redact_accounts(str(exc)))
            try:
                s.disconnect()
            except Exception as exc:  # noqa: BLE001 - evidence only
                self.ev.setdefault("close_errors", []).append(redact_accounts(str(exc)))


def _guarded(run: _Run, body) -> None:
    """The ONE way a step runs: every exception and every interruption goes through
    ``escaped`` (an ``Exception``, or a refusal at the wire, a ``ReadOnlyViolation`` that no
    ``except Exception`` catches: recorded, the halt is the ending); an interruption
    (``KeyboardInterrupt``, ``SystemExit``) has its message printed at once and then propagates
    (``run_step`` writes the evidence first)."""
    try:
        body(run)
    except BaseException as exc:
        run.escaped(exc)
        if isinstance(exc, (Exception, ReadOnlyViolation)):
            run.ev["error"] = redact_accounts(f"{type(exc).__name__}: {exc}")
            return
        run.interrupted(exc)
        raise
    finally:
        run.close()


def _unfillable_limit(s, q) -> Decimal:
    return X._tick_floor(q.bid * X.UNFILLABLE_FRACTION, Decimal(str(s.contract.min_tick)))


def _ack_halt(run: _Run, exc: OrderOutcomeUnknown, what: str) -> None:
    run.ev["reconciliation"] = {str(k): v for k, v in sorted((exc.reconciliation or {}).items())}
    run.end(f"{run.probe}_ACK_UNKNOWN", f"no acknowledgement of {what} within the wait (read-"
            f"only reconciliation: {run.ev['reconciliation'] or 'nothing'}); nothing was "
            "cancelled or re-sent", verdict="FAILED", halt=True)


def _single_unfillable(run: _Run, s, ref: str):
    """The quote, then ONE unfillable BUY 1 LMT (a tenth under the bid) of this probe. Returns
    (its order id, by_callback) or None after an ending (nothing sent, or a halt)."""
    q, reads = _tlt_quote(s)
    run.ev.setdefault("quote_reads", []).extend(reads)
    if q is None:
        run.retry(f"{run.probe}_NO_USABLE_QUOTE", f"no LIVE TLT quote with each side at most "
                  f"{QUOTE_MAX_AGE_SECONDS} s old; nothing was sent")
        return None
    limit = _unfillable_limit(s, q)
    run.ev.setdefault("orders", []).append({"ref": ref, "buy_limit": str(limit),
                                            "bid": str(q.bid), "ask": str(q.ask)})
    try:
        snap = run.place([OrderSpec(ref, "BUY", 1, "LMT", limit_price=limit)])[0]
    except OrderRefused as exc:
        if s.submissions_used == run.start_count:
            run.retry(f"{run.probe}_REFUSED", f"the guard refused {ref} ({exc}); nothing was sent")
        else:
            run.end(f"{run.probe}_REFUSED", f"the guard refused {ref} ({exc})",
                    verdict="FAILED")
        return None
    except OrderOutcomeUnknown as exc:
        _ack_halt(run, exc, ref)
        return None
    oid = snap.order_id
    run.ev.setdefault("placed", []).append(X._row(snap))
    ack = X._callback_ack(s, [oid])
    run.ev.setdefault("callback_ack", {}).update({str(k): v for k, v in ack.items()})
    run.ev.setdefault("working_order_messages", {})[str(oid)] = X._wire_of(s, oid)
    if snap.status == OrderStatus.REJECTED or s._tracks[oid].rejected:
        run.end(f"{run.probe}_REJECTED", f"the broker rejected {ref} (order {oid}: "
                f"{s._tracks[oid].rejected or 'no text'}); nothing was re-sent",
                verdict="FAILED")
        return None
    return oid, ack[oid]["ok"]


def _cancel_and_confirm(run: _Run, s, oid: int) -> bool:
    """The probe's own cancel of its unfillable order, confirmed by a later read; a fill or an
    unconfirmed cancel is a HALT (and ends here, False)."""
    if _status(s, oid) not in FINAL_STATUSES:
        try:
            run.ev.setdefault("cancel", []).append(X._row(s.cancel(oid)))
        except Exception as exc:  # noqa: BLE001 - the read decides
            run.ev.setdefault("cancel_errors", []).append(
                {"order_id": oid, "error": redact_accounts(str(exc))})
    confirmed, after, as_read = _cancelled_confirmed(s, (oid,))
    run.ev.setdefault("orders_as_read", {})[str(oid)] = as_read.get(oid)
    filled = _filled(s, oid) > 0 or any(r["order_id"] == oid
                                         for r in after["executions"].get("rows", []))
    if filled:
        run.end(f"{run.probe}_UNEXPECTED_FILL", f"the unfillable order {oid} FILLED (no stop "
                "protects it); nothing more was sent", verdict="FAILED", halt=True)
        return False
    if not confirmed:
        run.end(f"{run.probe}_CANCEL_NOT_CONFIRMED_BY_READ", "after its cancel the read shows "
                f"{X._as_read_text(oid, as_read[oid]) if oid in as_read else 'nothing'}; "
                "nothing was re-sent", verdict="FAILED", halt=True)
        return False
    return True


# --- the session checks -------------------------------------------------------------------------
def session_refusal(run: _Run) -> None:
    """Read-Only API ON: order mode must refuse to start; no order frame."""
    ev = run.ev
    s = X.PaperOrderSession(run.cfg)
    run.sessions.append(s)
    try:
        s.connect()
    except OrderModeSettingRefused as exc:
        ev.update(refused=True, refusal=redact_accounts(str(exc)),
                  read_only_settings=s.read_only_settings, precautions=s.api_precautions,
                  order_frames_sent=s.order_frames_sent)
        ok = (s.read_only_settings or {}).get("readOnlyApi") is True and s.order_frames_sent == 0
        ev.update(passed=ok, verdict="SHOWN" if ok else "FAILED", halt=False, retryable=not ok,
                  result="SESSION_REFUSAL_PASSED" if ok else "SESSION_REFUSAL_FAILED")
        if not ok:
            ev["why_failed"] = "SESSION_REFUSAL_FAILED: refused, but not because Read-Only API is ON"
        return
    run.s = s
    ev.update(refused=False, read_only_settings=s.read_only_settings, passed=False,
              verdict="FAILED", halt=False, retryable=True, result="SESSION_REFUSAL_FAILED",
              why_failed="SESSION_REFUSAL_FAILED: order mode STARTED: Read-Only API is OFF. Turn "
                         "it ON and run session-refusal again.")


def session_lookups(run: _Run) -> None:
    """Reads only: the four lookups; TLT 0 by the position read and by the session's own fills;
    no working order of ANY client; a LIVE TLT quote (each side at most 3 s old). Records the
    precaution box and the API log settings as TWS reports them. Repeatable until it passes."""
    ev = run.ev
    s = run.connect()
    c = s.contract
    ev["contract"] = {"con_id": c.con_id, "symbol": c.symbol, "min_tick": str(c.min_tick),
                      "primary_exchange": c.primary_exchange, "time_zone_id": c.time_zone_id,
                      "liquid_hours": c.liquid_hours}
    ev["lookups"] = look = _lookups(s)
    q, reads = _tlt_quote(s)
    ev["quote_reads"] = reads
    pos = sum((Decimal(r["quantity"]) for r in look["positions"].get("rows") or []
               if r["con_id"] == c.con_id), Decimal(0))
    implied = s._implied_position(c.con_id)
    ok_reads = all(v["completed"] for v in look.values())
    checks = {"lookups": ok_reads, "not_poisoned": not s.poisoned,
              "no_order_frame": s.order_frames_sent == 0,
              "tlt_flat": ok_reads and pos == 0 and implied == 0,
              "no_open_order": ok_reads and not look["open_orders"].get("rows"),
              "tlt_live": q is not None}
    ev["checks"] = checks
    ev["passed"] = all(checks.values())
    ev.update(verdict="SHOWN" if ev["passed"] else "FAILED", halt=False,
              retryable=not ev["passed"])
    if ev["passed"]:
        ev["result"] = "SESSION_LOOKUPS_PASSED"
        return
    ev["result"] = ("SESSION_LOOKUPS_NOT_FLAT" if not (checks["tlt_flat"]
                                                       and checks["no_open_order"]) else
                    "SESSION_LOOKUPS_QUOTE_NOT_USABLE" if not checks["tlt_live"] else
                    "SESSION_LOOKUPS_FAILED")
    ev["why_failed"] = (f"{ev['result']}: not shown: {[k for k, v in checks.items() if not v]} "
                        f"(TLT read {pos}, own fills {implied}). No order was sent; settle the "
                        "account in TWS if needed and run session-lookups again.")


# --- P1 -----------------------------------------------------------------------------------------
def p1(run: _Run) -> None:
    """The unfillable bracket (BUY 1 LMT a tenth under the bid, its SELL STP 1.00 under that);
    the parent cancelled and confirmed; THEN ``CHILD_OBSERVE_SECONDS`` sending and reading
    nothing; what TWS itself did to the child recorded; only then a child still working is
    cancelled; everything confirmed cancelled by a read; nothing executed; TLT 0. 2 submissions."""
    ev = run.ev
    s = run.connect()
    why = run.before_orders(s)
    if why:
        return run.retry("P1_PRECAUTIONS_UNCHECKED" if ev.get("precautions_unchecked") else
                         "P1_TOO_LATE" if ev.get("too_late") else "P1_REFUSED", why)
    q, reads = _tlt_quote(s)
    ev["quote_reads"] = reads
    if q is None:
        return run.retry("P1_NO_USABLE_QUOTE", f"no LIVE TLT quote with each side at most "
                         f"{QUOTE_MAX_AGE_SECONDS} s old; nothing was sent")
    tick = Decimal(str(s.contract.min_tick))
    limit = _unfillable_limit(s, q)
    stop = X._tick_floor(limit - X.STOP_DISTANCE, tick)
    ref = "TB-P1"
    ev["bracket"] = {"buy_limit": str(limit), "sell_stop": str(stop), "bid": str(q.bid)}
    try:
        snaps = run.place([OrderSpec(ref, "BUY", 1, "LMT", limit_price=limit),
                           OrderSpec(f"{ref}.STP", "SELL", 1, "STP", stop_price=stop)])
    except OrderRefused as exc:
        return run.retry("P1_REFUSED", f"the guard refused the bracket ({exc}); nothing was sent")
    except PartialBracket as exc:
        ev["partial_bracket"] = redact_accounts(str(exc))
        return run.end("P1_PARTIAL_BRACKET_PARENT_CANCEL_REQUESTED", "the bracket was accepted "
                       f"only in part ({ev['partial_bracket']}); the session asked the parent's "
                       "cancel; nothing was re-sent", verdict="FAILED", halt=True)
    except OrderOutcomeUnknown as exc:
        return _ack_halt(run, exc, "the bracket")
    parent, child = (x.order_id for x in snaps)
    ev["placed"] = [X._row(x) for x in snaps]
    ack = X._callback_ack(s, [parent, child])
    ev["callback_ack"] = {str(k): v for k, v in ack.items()}
    ev["working_order_messages"] = {str(k): X._wire_of(s, k) for k in (parent, child)}
    by_callback = all(r["ok"] for r in ack.values())
    if any(s._tracks[k].rejected or _status(s, k) == OrderStatus.REJECTED
           for k in (parent, child)):
        for k in (parent, child):  # the parent first; the read decides (end: flat, or a halt)
            if _status(s, k) not in FINAL_STATUSES:
                try:
                    s.cancel(k)
                except Exception as exc:  # noqa: BLE001 - the read decides
                    ev.setdefault("cancel_errors", []).append(redact_accounts(str(exc)))
        _, _, as_read = _cancelled_confirmed(s, (parent, child))
        text = "; ".join(X._as_read_text(k, v) for k, v in as_read.items())
        return run.end("P1_REJECTED", f"the broker rejected part of the bracket ({text})",
                       verdict="FAILED")
    time.sleep(X.READ_BACK_WAIT_SECONDS)
    ev["read_back"] = _lookups(s)
    try:
        ev["cancel"] = [X._row(s.cancel(parent))]
    except Exception as exc:  # noqa: BLE001 - the parent's state decides
        ev["cancel_errors"] = [{"order_id": parent, "error": redact_accounts(str(exc))}]
    if _filled(s, parent) > 0:
        return run.end("P1_UNEXPECTED_FILL", f"the unfillable entry (order {parent}) FILLED; its "
                       f"stop (order {child}) was left as it is: it protects the share",
                       verdict="FAILED", halt=True)
    if _status(s, parent) not in (OrderStatus.CANCELLED, OrderStatus.API_CANCELLED):
        return run.end("P1_PARENT_NOT_CONFIRMED_CANCELLED", f"the parent (order {parent}) was "
                       f"not confirmed cancelled (status {_status(s, parent)}); its stop child "
                       "was left alone", verdict="FAILED", halt=True)
    # THE WAIT: from the parent's confirmed cancel, nothing is sent and nothing is read
    confirmed_at = time.monotonic()
    frames_before = s.order_frames_sent
    time.sleep(CHILD_OBSERVE_SECONDS)
    observed = time.monotonic()
    frames_during = s.order_frames_sent - frames_before
    with s._cond:
        cancel_at = next((e["mono"] for e in s.order_events if e["event"] == "SENT_CANCEL"
                          and e["order_id"] == parent), confirmed_at)
        cbs = [{"event": e["event"], "status": e.get("status"), "code": e.get("code"),
                "at": e["at"], "seconds_after_parent_cancel": round(e["mono"] - cancel_at, 3)}
               for e in s.order_events if e["order_id"] == child and cancel_at < e["mono"] <= observed
               and e["event"] in ("openOrder", "orderStatus", "error")]
    child_status = _status(s, child)
    seen = _lookups(s)
    as_seen = X._orders_as_read(seen, (child,))[child]
    tws = {"wait_seconds": CHILD_OBSERVE_SECONDS, "frames_sent_during_wait": frames_during,
           "callbacks_within_wait": cbs,
           "status_after_wait": None if child_status is None else child_status.value,
           **{f: as_seen[f] for f in ("in_open_orders", "open_status", "completed_status",
                                      "completed_reason")}}
    tws["tws_cancelled_the_child"] = (child_status in (OrderStatus.CANCELLED,
                                                       OrderStatus.API_CANCELLED)
                                      or as_seen["completed_status"] in X.CANCELLED_TEXT)
    ev["child_on_parent_cancel"] = tws
    if child_status not in FINAL_STATUSES:
        try:
            ev["cancel"].append(X._row(s.cancel(child)))
        except Exception as exc:  # noqa: BLE001 - the read decides
            ev.setdefault("cancel_errors", []).append({"order_id": child,
                                                       "error": redact_accounts(str(exc))})
    tws["cancelled_by"] = "TWS" if tws["tws_cancelled_the_child"] else "this runner"
    confirmed, after, as_read = _cancelled_confirmed(s, (parent, child))
    ev["after_cancel"] = after
    ev["orders_as_read"] = {str(k): v for k, v in as_read.items()}
    if any(_filled(s, k) > 0 for k in (parent, child)) or any(
            r["order_id"] in (parent, child) for r in after["executions"].get("rows", [])):
        return run.end("P1_UNEXPECTED_FILL", "an execution of the unfillable bracket was read "
                       "(a child that fired without its parent would leave the account SHORT one "
                       "share); nothing more was sent", verdict="FAILED", halt=True)
    if not confirmed:
        text = "; ".join(X._as_read_text(k, v) for k, v in as_read.items())
        return run.end("P1_CANCEL_NOT_CONFIRMED_BY_READ", f"after the cancels the read shows "
                       f"{text}; nothing was re-sent", verdict="FAILED", halt=True)
    used = s.submissions_used
    proof = {"callback_ack": ev["callback_ack"], "child_on_parent_cancel": tws,
             "submissions": [run.start_count, used]}
    passed = by_callback and frames_during == 0 and used == run.start_count + 2
    if passed:
        return run.end("P1_PASSED", "", verdict="SHOWN", passed=True, proof=proof)
    return run.end("P1_ACK_NOT_BY_CALLBACK" if not by_callback else "P1_FAILED",
                   f"acknowledged by callback {by_callback}, frames during the wait "
                   f"{frames_during}, submissions {run.start_count} -> {used}; every order is "
                   "cancelled (confirmed by a read)", verdict="FAILED", proof=proof)


# --- P2 -----------------------------------------------------------------------------------------
P2_UNCHECK = ("P2 needs your hand in TWS, BEFORE this script connects: in the paper TWS, "
              "Global Configuration > API > Precautions: UNCHECK 'Bypass Order Precautions for "
              "API Orders', then Apply and OK. Then type UNCHECKED and press Enter (anything else "
              "ends P2 with nothing sent). The script then READS the box from TWS; it does not "
              "take your word for it.")
P2_RECHECK = ("Now CHECK 'Bypass Order Precautions for API Orders' again in TWS (Global "
              "Configuration > API > Precautions), as it was on 1 December: every later order "
              "probe reads the box and refuses, sending nothing, while it reads unchecked.")


def p2(run: _Run) -> None:
    """With the owner's hand: the precaution box UNCHECKED (read from TWS's own config answer,
    never assumed), ONE unfillable BUY; acknowledged by callback within the wait?; cancelled and
    confirmed; nothing executed; TLT 0. 1 submission."""
    ev = run.ev
    word = _ask(P2_UNCHECK)
    ev["owner_said"] = word
    if word != WORD_UNCHECKED:
        return run.retry("P2_OWNER_DID_NOT_CONFIRM", f"the owner typed {word!r}, not "
                         f"{WORD_UNCHECKED}; nothing was connected or sent", reads=False)
    s = run.connect()
    bypass = (s.api_precautions or {}).get("bypassOrderPrecautions")
    ev["bypass_as_read"] = bypass
    if bypass is not False:
        return run.retry("P2_PRECAUTIONS_NOT_UNCHECKED_AS_READ", "TWS's config answer reads "
                         f"bypassOrderPrecautions={bypass!r} (None: absent), not False: the box "
                         "is not shown unchecked; nothing was sent")
    why = run.before_orders(s, precautions=False)
    if why:
        return run.retry("P2_TOO_LATE" if ev.get("too_late") else "P2_REFUSED", why)
    got = _single_unfillable(run, s, "TB-P2")
    if got is None:
        if ev.get("result") == "P2_ACK_UNKNOWN":
            ev["why_failed"] += (" With the box unchecked, TWS may be showing a message or a "
                                 "dialog about this order: look for it in the TWS window and for "
                                 "the order itself; cancel the order there if it shows working "
                                 "or held. " + P2_RECHECK)
            ev["proof"] = {"bypass_as_read": bypass, "acknowledged": False}
        return
    oid, by_callback = got
    if not _cancel_and_confirm(run, s, oid):
        return
    used = s.submissions_used
    proof = {"bypass_as_read": bypass, "callback_ack": ev["callback_ack"],
             "submissions": [run.start_count, used]}
    if by_callback and used == run.start_count + 1:
        run.end("P2_PASSED", "", verdict="SHOWN", passed=True, proof=proof)
    else:
        run.end("P2_ACK_NOT_BY_CALLBACK" if not by_callback else "P2_FAILED",
                f"acknowledged by callback {by_callback} with the box unchecked; submissions "
                f"{run.start_count} -> {used}; the order is cancelled (confirmed by a read)",
                verdict="FAILED", proof=proof)
    ev["owner_next"] = P2_RECHECK
    if ev.get("why_failed"):
        ev["why_failed"] += " " + P2_RECHECK


# --- P3 -----------------------------------------------------------------------------------------
def p3(run: _Run) -> None:
    """ONE unfillable BUY acknowledged; the session DISCONNECTS; a NEW session (the same client
    id) connects, finds the order by its reference in the broker's open orders and cancels it by
    the id found there; the cancel confirmed by a read; nothing executed; TLT 0. 1 submission."""
    ev = run.ev
    a = run.connect()
    why = run.before_orders(a)
    if why:
        return run.retry("P3_PRECAUTIONS_UNCHECKED" if ev.get("precautions_unchecked") else
                         "P3_TOO_LATE" if ev.get("too_late") else "P3_REFUSED", why)
    ref = "TB-P3"
    got = _single_unfillable(run, a, ref)
    if got is None:
        return
    oid, by_callback = got
    with a._cond:
        perm = a._tracks[oid].perm_id
    ev["before_disconnect"] = {"order_id": oid, "perm_id_present": perm > 0,
                               "maintain_and_resubmit_on_reconnect": (a.api_settings_read or {})
                               .get("maintainAndResubmitOrdersOnReconnect")}
    run.disconnect(a)
    ev["disconnected_at"] = datetime.now(UTC).isoformat(timespec="microseconds")
    time.sleep(RECONNECT_PAUSE_SECONDS)
    b = run.connect()
    t0 = time.monotonic()
    found = X._lookup("open_orders", b.open_orders, X._row)
    done = X._lookup("completed_orders", b.completed_orders, X._row)
    rows = [r for r in found.get("rows", []) if r["experiment_prefix"] and r["order_ref"] == ref]
    row = next((r for r in rows if r["reason"] != X.LOCAL_ONLY), None)
    finished = [r for r in done.get("rows", []) if r["experiment_prefix"] and r["order_ref"] == ref]
    ev["after_reconnect"] = {"open_orders": found, "completed_orders": done, "by_reference": row,
                             "completed_by_reference": finished,
                             "read_seconds_after_connect": round(time.monotonic() - t0, 3)}
    if row is None:
        if finished and all(r["raw_status"] in X.CANCELLED_TEXT for r in finished):
            return run.end("P3_NOT_WORKING_AFTER_RECONNECT", f"after the reconnect {ref} is not "
                           "in the broker's open orders and its completed row reads "
                           f"{finished[0]['raw_status']}: it ended with the first session; no "
                           "cancel was sent", verdict="NOT SHOWN",
                           proof={"after_reconnect": ev["after_reconnect"]})
        return run.end("P3_ORDER_NOT_FOUND_AFTER_RECONNECT", f"after the reconnect {ref} (order "
                       f"{oid}) is in neither the broker's open orders nor its completed orders: "
                       "its state is UNKNOWN; nothing was sent. If TWS shows it working, CANCEL "
                       f"ORDER {oid} IN THE TWS WINDOW AT ONCE", verdict="FAILED", halt=True)
    if not row["own"]:
        return run.end("P3_NOT_OWN_AFTER_RECONNECT", f"after the reconnect the row for {ref} "
                       f"carries client id {row['client_id']}, not this client's: the bot cannot "
                       f"cancel it. CANCEL ORDER {row['order_id']} ({ref}, BUY 1 TLT) IN THE TWS "
                       "WINDOW AT ONCE", verdict="FAILED", halt=True)
    ev["cancel_by_reference"] = {"order_id_found": row["order_id"],
                                 "same_id": row["order_id"] == oid}
    run_ok = _cancel_and_confirm(run, b, row["order_id"])
    if not run_ok:
        return
    used = b.submissions_used
    proof = {"callback_ack": ev["callback_ack"], "after_reconnect": ev["after_reconnect"],
             "orders_as_read": ev["orders_as_read"], "submissions": [run.start_count, used]}
    if by_callback and used == run.start_count + 1:
        return run.end("P3_PASSED", "", verdict="SHOWN", passed=True, proof=proof)
    run.end("P3_ACK_NOT_BY_CALLBACK" if not by_callback else "P3_FAILED",
            f"acknowledged by callback {by_callback}; submissions {run.start_count} -> {used}; "
            "the order is cancelled (confirmed by a read)", verdict="FAILED", proof=proof)


# --- P4 -----------------------------------------------------------------------------------------
def _p4_reads(run: _Run, s) -> dict:
    """Every order of the session's journal and every execution earlier steps recorded: is each
    in the day's completed orders and executions, with its reference?"""
    look = _lookups(s)
    entries = s._counter.entries
    refs = {}
    for e in entries:
        refs[e["order_id"]] = e["order_ref"].split(":", 1)[-1]
    seen_execs = {}
    for name in run.plan:
        old = _read_json(evidence_path(run.cfg, run.day, name)) or {}
        for r in old.get("executions") or []:
            if r.get("experiment_prefix") and r.get("exec_id"):
                seen_execs[r["exec_id"]] = r
    done = {r["order_id"]: r for r in look["completed_orders"].get("rows", []) if r["own"]}
    execs = {r["exec_id"]: r for r in look["executions"].get("rows", [])}
    orders = {str(k): {"order_ref": v, "completed_row": done.get(k),
                       "shown": k in done and done[k]["order_ref"] == v
                       and done[k]["experiment_prefix"]} for k, v in sorted(refs.items())}
    executions = {k: {"recorded": v, "read": execs.get(k),
                      "shown": k in execs and execs[k]["order_ref"] == v["order_ref"]}
                  for k, v in sorted(seen_execs.items())}
    complete = (all(v["completed"] for v in look.values())
                and all(o["shown"] for o in orders.values())
                and all(x["shown"] for x in executions.values()))
    return {"lookups": look, "orders": orders, "executions_expected": executions,
            "complete": complete,
            "read_at": datetime.now(UTC).isoformat(timespec="microseconds")}


def p4(run: _Run, second: bool = False) -> None:
    """Reads only: the day's completed orders and executions hold every order of this session
    (its journal) and every execution an earlier probe recorded, each with its reference; at
    the end of the session and once more an hour later (``P4-second-read``)."""
    ev = run.ev
    s = run.connect()
    state = X._position_state(s)
    if not _flat_clear(state):
        return run.end("P4_NOT_FLAT", "the account does not read flat with nothing of this client "
                       "working", verdict="FAILED", halt=True)
    got = ev["p4"] = _p4_reads(run, s)
    ev["p4_read_at"] = X._wall_clock().isoformat()
    proof = {"orders": got["orders"], "executions": got["executions_expected"],
             "read_at": got["read_at"]}
    if second:
        first = _read_json(evidence_path(run.cfg, run.day, "P4")) or {}
        proof["first_read"] = {"read_at": (first.get("p4") or {}).get("read_at"),
                               "complete": (first.get("p4") or {}).get("complete")}
        proof["lost_since_first"] = sorted(
            k for k, v in ((first.get("p4") or {}).get("orders") or {}).items()
            if v.get("shown") and not got["orders"].get(k, {}).get("shown"))
        ok = got["complete"] and proof["first_read"]["complete"] and not proof["lost_since_first"]
        return run.end("P4_PASSED" if ok else "P4_SECOND_READ_INCOMPLETE",
                       "" if ok else "the second read does not show every row of the session "
                       f"with its reference (lost since the first: {proof['lost_since_first']})",
                       verdict="SHOWN" if ok else "FAILED", passed=ok, proof=proof)
    run.end("P4_FIRST_READ_COMPLETE" if got["complete"] else "P4_FIRST_READ_INCOMPLETE",
            "" if got["complete"] else "the first read does not show every row of the session "
            "with its reference", verdict="NOT SHOWN" if got["complete"] else "FAILED",
            passed=got["complete"], proof=proof)


# --- P5 -----------------------------------------------------------------------------------------
def _read_back(s, oid: int, sent: float) -> dict:
    t0 = time.monotonic()
    try:
        rows = s.open_orders()
        row = next((o for o in rows if o.own and o.order_id == oid), None)
        err = None
    except Exception as exc:  # noqa: BLE001 - evidence: the read failed
        row, err = None, redact_accounts(f"{type(exc).__name__}: {exc}")
    t1 = time.monotonic()
    return {"issued_seconds_after_send": round(t0 - sent, 3),
            "answered_seconds_after_send": round(t1 - sent, 3), "completed": err is None,
            "error": err, "in_broker_answer": row is not None and row.reason != X.LOCAL_ONLY,
            "status": None if row is None else row.status.value,
            "only_from_session_state": row is not None and row.reason == X.LOCAL_ONLY}


def p5(run: _Run) -> None:
    """Three unfillable BUYs, one after the other: each read back (the broker's open orders) at
    once and again ``P5_SECOND_READ_SECONDS`` after its send, then cancelled and confirmed before
    the next. 3 submissions."""
    ev = run.ev
    s = run.connect()
    why = run.before_orders(s)
    if why:
        return run.retry("P5_PRECAUTIONS_UNCHECKED" if ev.get("precautions_unchecked") else
                         "P5_TOO_LATE" if ev.get("too_late") else "P5_REFUSED", why)
    results = ev["read_backs"] = []
    for i in range(1, P5_ORDERS + 1):
        got = _single_unfillable(run, s, f"TB-P5-{i}")
        if got is None:
            return
        oid, by_callback = got
        sent = _sent_mono(s, oid) or time.monotonic()
        first = _read_back(s, oid, sent)
        delay = sent + P5_SECOND_READ_SECONDS - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        second = _read_back(s, oid, sent)
        results.append({"order_id": oid, "by_callback": by_callback,
                        "ack": ev["callback_ack"][str(oid)], "at_once": first,
                        "at_one_second": second})
        if not _cancel_and_confirm(run, s, oid):
            return
    used = s.submissions_used
    reads_ok = all(r["at_once"]["completed"] and r["at_one_second"]["completed"] for r in results)
    acked = all(r["by_callback"] for r in results)
    proof = {"read_backs": results, "submissions": [run.start_count, used]}
    if reads_ok and acked and used == run.start_count + P5_ORDERS:
        return run.end("P5_PASSED", "", verdict="SHOWN", passed=True, proof=proof)
    run.end("P5_ACK_NOT_BY_CALLBACK" if not acked else "P5_FAILED",
            f"reads completed {reads_ok}, acknowledged by callback {acked}, submissions "
            f"{run.start_count} -> {used}; every order is cancelled (confirmed by a read)",
            verdict="FAILED", proof=proof)


# --- P6 -----------------------------------------------------------------------------------------
def p6(run: _Run) -> None:
    """With the owner's hand, the bot only READS: he places one unfillable TLT BUY by hand in
    TWS; the bot reads open orders, completed orders (API only, and with orders placed by hand)
    and executions; the bot's own cancel path refuses that order (nothing is sent); he cancels it
    by hand; the bot reads again. 0 submissions."""
    ev = run.ev
    s = run.connect()
    state = X._position_state(s)
    if not _flat_clear(state):
        return run.end("P6_NOT_FLAT", "the account does not read flat with nothing of this client "
                       "working before the order by hand", verdict="FAILED", halt=True)
    try:
        X._check_time_to_close(s.contract, "P6", X._wall_clock(),
                               TP.PROBES["P6"].longest_seconds)
    except StepRefused as exc:
        return run.retry("P6_TOO_LATE", str(exc))
    q, reads = _tlt_quote(s)
    ev["quote_reads"] = reads
    if q is None:
        return run.retry("P6_NO_USABLE_QUOTE", "no LIVE TLT quote to suggest an unfillable "
                         "price from; nothing was asked of the owner")
    price = _unfillable_limit(s, q)
    ev["suggested"] = {"buy_limit": str(price), "bid": str(q.bid)}
    frames0 = s.order_frames_sent
    run.owner_acted = True  # from here on an order by hand may exist: any escape is a halt
    word = _ask(f"P6 needs your hand in TWS: in the paper TWS, place BY HAND one order: BUY 1 "
                f"TLT, limit {price}, DAY, regular hours only, and transmit it. Nothing else. "
                "When TWS shows it working, type PLACED and press Enter (anything else ends P6; "
                "if you placed it anyway, cancel it in TWS).")
    ev["owner_said_placed"] = word

    def read_all() -> dict:
        return {"open_orders": X._lookup("open_orders", s.open_orders, X._row),
                "completed_api_only": X._lookup("completed_orders", s.completed_orders, X._row),
                "completed_with_manual": X._lookup(
                    "completed_orders", lambda: s.completed_orders(api_only=False), X._row),
                "executions": X._lookup("executions", s.executions, _exec_row)}

    def foreign_working(look: dict) -> list[dict]:
        # open_orders() lists only orders that are not final: another client's row is working
        return [r for r in look["open_orders"].get("rows", []) if not r["own"]]

    first = ev["after_placed"] = read_all()
    seen = foreign_working(first)
    if word != WORD_PLACED:
        if seen or not first["open_orders"].get("completed"):
            return run.end("P6_MANUAL_ORDER_STILL_WORKING", f"the owner typed {word!r}, and the "
                           f"read shows another client's TLT order working ({seen}) or could not "
                           "be made: cancel it in the TWS window", verdict="FAILED", halt=True)
        return run.retry("P6_NOT_PLACED", f"the owner typed {word!r}, not {WORD_PLACED}; the "
                         "bot sent nothing")
    # the bot's own cancel path for such an order: refused locally, nothing is sent
    tried = ev["bot_cancel"] = []
    for r in seen:
        if r["order_id"] in s._tracks:
            tried.append({"order_id": r["order_id"], "tried": False,
                          "why": "the id is also one of this client's: not tried"})
            continue
        before = s.order_frames_sent
        try:
            s.cancel(r["order_id"])
            tried.append({"order_id": r["order_id"], "tried": True, "refused": None,
                          "frames_sent": s.order_frames_sent - before})
        except Exception as exc:  # noqa: BLE001 - the expected refusal: recorded
            tried.append({"order_id": r["order_id"], "tried": True,
                          "refused": redact_accounts(f"{type(exc).__name__}: {exc}"),
                          "frames_sent": s.order_frames_sent - before})
    word2 = _ask("Now cancel that order BY HAND in TWS. When TWS shows it Cancelled, type "
                 "CANCELLED and press Enter.")
    ev["owner_said_cancelled"] = word2
    second = ev["after_cancelled"] = read_all()
    still = foreign_working(second)
    manual_done = [r for r in second["completed_with_manual"].get("rows", []) if not r["own"]]
    api_done = [r for r in second["completed_api_only"].get("rows", []) if not r["own"]]
    proof = {"seen_in_open_orders": seen, "bot_cancel": tried,
             "bot_frames_sent": s.order_frames_sent - frames0,
             "after_cancel_open_orders_foreign": still,
             "completed_api_only_foreign_rows": api_done,
             "completed_with_manual_foreign_rows": manual_done,
             "executions_rows": second["executions"].get("rows"),
             "executions": "NOT SHOWN: the order by hand is unfillable by design"}
    if still or not second["open_orders"].get("completed"):
        return run.end("P6_MANUAL_ORDER_STILL_WORKING", f"after the owner's {word2!r} the read "
                       f"still shows another client's TLT order working ({still}) or could not be "
                       "made: CANCEL IT IN THE TWS WINDOW AT ONCE", verdict="FAILED", halt=True,
                       proof=proof)
    if not seen:
        return run.end("P6_NOT_SEEN", "after the owner placed it, the bot's read of open orders "
                       "did not show an order of another client", verdict="FAILED", proof=proof)
    ok = (proof["bot_frames_sent"] == 0 and all(t.get("refused") or not t["tried"]
                                                 for t in tried))
    run.end("P6_PASSED" if ok else "P6_FAILED", "" if ok else "the bot's cancel path did not "
            "refuse the order by hand", verdict="SHOWN" if ok else "FAILED", passed=ok,
            proof=proof)


# --- P9 -----------------------------------------------------------------------------------------
def _cancel_and_watch(run: _Run, s, oid: int, label: str) -> dict:
    """P9: ONE cancel for ``oid`` (an ended order or the unused control id), every answer within
    ``CANCEL_ANSWER_WAIT_SECONDS`` as the session receives it, then the three reads twice. The
    count must not change."""
    rec: dict = {"label": label, "order_id": oid, "submissions_before": s.submissions_used}
    t0 = time.monotonic()
    frames0 = s.order_frames_sent
    try:
        s.cancel_ended(oid)
        rec["sent"] = s.order_frames_sent - frames0 == 1
    except Exception as exc:  # noqa: BLE001 - recorded: no cancel was sent
        rec.update(sent=False, refused=redact_accounts(f"{type(exc).__name__}: {exc}"))
    rec["sent_at"] = datetime.now(UTC).isoformat(timespec="microseconds")
    time.sleep(CANCEL_ANSWER_WAIT_SECONDS)
    with s._cond:
        answers = [{"code": a["code"], "message": a["message"], "at": a["at"],
                    "seconds_after_send": round(a["mono"] - t0, 3)}
                   for a in s.cancel_answers if a["order_id"] == oid and a["mono"] >= t0]
        events = [{"event": e["event"], "status": e.get("status"), "at": e["at"],
                   "seconds_after_send": round(e["mono"] - t0, 3)}
                  for e in s.order_events if e["order_id"] == oid and e["mono"] >= t0
                  and e["event"] in ("openOrder", "orderStatus")]
    rec.update(answer_wait_seconds=CANCEL_ANSWER_WAIT_SECONDS, answers=answers,
               status_messages=events, answered=bool(answers or events))
    reads = rec["reads"] = []
    for k in range(P9_READS):
        if k:
            time.sleep(X.READ_BACK_WAIT_SECONDS)
        look = _lookups(s)
        opened = [r for r in look["open_orders"].get("rows", []) if r["order_id"] == oid
                  and r["own"]]
        reads.append({
            "seconds_after_send": round(time.monotonic() - t0, 3),
            "completed": {n: v["completed"] for n, v in look.items()},
            "open_orders_rows": opened,
            "listed_working": [r for r in opened if r["reason"] != X.LOCAL_ONLY
                               and r["raw_status"] not in X.CANCELLED_TEXT + ("Filled",)],
            "completed_rows": [{"order_id": r["order_id"], "status": r["raw_status"],
                                "filled": r["filled"], "order_ref": r["order_ref"]}
                               for r in look["completed_orders"].get("rows", [])
                               if r["order_id"] == oid and r["own"]],
            "executions": [r for r in look["executions"].get("rows", [])
                           if r["order_id"] == oid]})
    rec["submissions_after"] = s.submissions_used
    rec["count_unchanged"] = rec["submissions_after"] == rec["submissions_before"]
    rec["complete"] = (rec.get("sent") is True and rec["count_unchanged"]
                       and all(all(r["completed"].values()) for r in reads))
    return rec


def p9(run: _Run) -> None:
    """ONE unfillable BUY, cancelled and confirmed Cancelled; then a cancel for the same ENDED
    order id again, a cancel for an UNUSED order id of this client (the control), and after a
    reconnect the ended order's cancel once more: each answer recorded as the session receives
    it (code and text, or none within the wait), and after each the three reads (open orders,
    completed orders, executions). 1 submission; the cancels count nothing."""
    ev = run.ev
    a = run.connect()
    why = run.before_orders(a)
    if why:
        return run.retry("P9_PRECAUTIONS_UNCHECKED" if ev.get("precautions_unchecked") else
                         "P9_TOO_LATE" if ev.get("too_late") else "P9_REFUSED", why)
    got = _single_unfillable(run, a, "TB-P9")
    if got is None:
        return
    oid, _ = got  # the acknowledgement is recorded (callback_ack); P9 asks about the cancels
    if not _cancel_and_confirm(run, a, oid):
        return
    recs = ev["cancels"] = []
    recs.append(_cancel_and_watch(run, a, oid, "ended order, same session"))
    control = a.unused_order_id()
    ev["control_order_id"] = control
    recs.append(_cancel_and_watch(run, a, control, "unused order id (control)"))
    run.disconnect(a)
    time.sleep(RECONNECT_PAUSE_SECONDS)
    b = run.connect()
    recs.append(_cancel_and_watch(run, b, oid, "ended order, after a reconnect"))
    ended, ctl = recs[0], recs[1]
    key = (lambda r: sorted({x["code"] for x in r["answers"]}))
    if not (ended.get("sent") and ctl.get("sent")):
        differs = "NOT SHOWN"
    else:
        differs = "YES" if key(ended) != key(ctl) else "NO"
    listed = [{"cancel": r["label"], "read": k + 1, "seconds_after_send": x["seconds_after_send"],
               "rows": x["listed_working"]}
              for r in (recs[0], recs[2]) for k, x in enumerate(r["reads"]) if x["listed_working"]]
    n_reads = sum(len(r["reads"]) for r in (recs[0], recs[2]))
    lines = {
        "a cancel of an ended order is answered differently from a cancel of an unknown order":
            {"answer": differs, "ended": key(ended), "unknown": key(ctl),
             "ended_texts": [x["message"] for x in ended["answers"]],
             "unknown_texts": [x["message"] for x in ctl["answers"]]},
        "an ended order was listed as working again by a read":
            {"answer": "YES" if listed else f"NO in {n_reads} reads", "where": listed}}
    ev["p9_lines"] = lines
    used = b.submissions_used
    complete = all(r["complete"] for r in recs)
    proof = {"lines": lines, "cancels": recs, "submissions": [run.start_count, used],
             "callback_ack": ev["callback_ack"]}
    if complete and used == run.start_count + 1:
        return run.end("P9_PASSED", "", verdict="SHOWN", passed=True, proof=proof)
    run.end("P9_RECORD_INCOMPLETE", f"a cancel was not sent, a read failed or the count changed "
            f"(complete per cancel {[r['complete'] for r in recs]}, submissions "
            f"{run.start_count} -> {used})", verdict="FAILED", proof=proof)


# --- P7 (with P8 inside its hold) ---------------------------------------------------------------
class _P7:
    """BUY 1 TLT at the ask with its SELL STP; protection confirmed; HOLD 30 s (P8's position
    reads inside, when named); protection again; the stop MOVED to one tick under the bid so that
    it fires; within ``FIRE_WAIT_SECONDS`` its fill, then the flat reconciled end. No fire: the
    fallback, ONE limit close at the bid (the stop cancelled and confirmed first; unfilled: the
    close cancelled and confirmed and the stop placed again, then a halt with the share held).
    Never two SELLs at once; every way out by an exception goes through ``secure`` (a SELL that
    filled while another SELL of this probe works: that one cancelled and confirmed, else a halt
    naming it) and ``escaped``. At most 5 submissions: 2 + 1 + 1 + 1."""

    def __init__(self, run: _Run, with_p8: bool) -> None:
        self.run, self.ev, self.with_p8 = run, run.ev, with_p8
        self.s = run.s
        self.entry = self.stop = self.close = self.restored = 0
        self.ref = "TB-P7"
        self.stop_level: Decimal | None = None
        self.moved_level: Decimal | None = None
        self.fill_at: float | None = None
        self.timeline = run.ev["timeline"] = []
        self.p8: dict = {"named": with_p8, "reads": [], "interval_seconds": P8_INTERVAL_SECONDS,
                         "tolerance_seconds": P8_TOLERANCE_SECONDS}
        run.ev["p8"] = self.p8
        run.secure = self.secure
        run.memory_hazard = self.memory_hazard

    def mark(self, what: str, **detail) -> None:
        self.timeline.append({"what": what, "at": datetime.now(UTC).isoformat(
            timespec="microseconds"), "mono": round(time.monotonic(), 6), **detail})

    def sells(self) -> list[int]:
        return [k for k in (self.stop, self.close, self.restored) if k]

    def sell_fill(self) -> int | None:
        return next((k for k in self.sells() if _filled(self.s, k) > 0), None)

    def stop_fill(self) -> int | None:
        return self.stop if self.stop and _filled(self.s, self.stop) > 0 else None

    def held_seconds(self) -> float:
        return 0.0 if self.fill_at is None else time.monotonic() - self.fill_at

    # --- the hazard: a SELL of a share that is gone ---
    def secure(self, note: dict) -> bool:
        """On any escape: if a SELL of this probe filled while another SELL of it works, that
        other one is cancelled and confirmed by a read; not confirmed: a HALT naming it. True:
        the probe ended here. Sends only that cancel."""
        s = self.s
        if s is None:
            return False
        if not (self.entry and self.stop):
            self.ids_from_session()
        sold = self.sell_fill()
        if sold is None:
            return False
        others = [k for k in self.sells() if k != sold and _status(s, k) not in FINAL_STATUSES]
        note["sold_by"] = sold
        for k in others:
            try:
                s.cancel(k)
            except Exception as exc:  # noqa: BLE001 - the read decides
                note.setdefault("cancel_errors", []).append(redact_accounts(str(exc)))
        if not others:
            return False
        confirmed, _, as_read = _cancelled_confirmed(s, others)
        note["others_as_read"] = {str(k): v for k, v in as_read.items()}
        if confirmed and not any(_filled(s, k) > 0 for k in others):
            return False
        named = ", ".join(f"ORDER {k}" for k in others)
        self.run.end("P7_SELL_NOT_CONFIRMED_CANCELLED", f"order {sold} sold the share, and "
                     f"another SELL of this probe could not be confirmed cancelled (as read: "
                     f"{note['others_as_read']}). CANCEL {named} IN THE TWS WINDOW AT ONCE: it "
                     "would sell a share that is no longer held", verdict="FAILED", halt=True)
        return True

    def memory_hazard(self) -> str:
        """No I/O (the session's own record): when a SELL of this probe has reported a fill and
        another SELL of it was not last known final, name that other one for the owner."""
        if self.s is None:
            return ""
        sold = self.sell_fill()
        if sold is None:
            return ""
        others = [k for k in self.sells() if k != sold
                  and _status(self.s, k) not in FINAL_STATUSES]
        if not others:
            return ""
        return (f" Order {sold} sold the share; " + ", ".join(f"CANCEL ORDER {k}" for k in others)
                + " IN THE TWS WINDOW AT ONCE if it shows working: it would sell a share that "
                "is no longer held.")

    def ids_from_session(self) -> None:
        with self.s._cond:
            sent = {t.proposed.order_ref: t.order_id for t in self.s._tracks.values()
                    if t.own and t.proposed is not None}
        self.entry = self.entry or sent.get(self.ref, 0)
        self.stop = self.stop or sent.get(f"{self.ref}.STP", 0)
        self.close = self.close or sent.get(f"{self.ref}.CLOSE", 0)
        self.restored = self.restored or sent.get(f"{self.ref}.STP2", 0)

    # --- the steps ---
    def steps(self) -> None:
        run, s, ev = self.run, self.s, self.ev
        q, reads = _tlt_quote(s)
        ev["quote_reads"] = reads
        if q is None:
            return run.retry("P7_NO_USABLE_QUOTE", f"no LIVE TLT quote with each side at most "
                             f"{QUOTE_MAX_AGE_SECONDS} s old; nothing was sent")
        tick = Decimal(str(s.contract.min_tick))
        ticks = run.cfg.stage3_entry_allowance_ticks
        entry_px = q.ask + ticks * tick
        self.stop_level = X._tick_floor(entry_px - X.STOP_DISTANCE, tick)
        ev["levels"] = {"bid": str(q.bid), "ask": str(q.ask), "allowance_ticks": ticks,
                        "entry_limit": str(entry_px), "stop": str(self.stop_level)}
        self.mark("bracket sent")
        try:
            snaps = run.place([OrderSpec(self.ref, "BUY", 1, "LMT", limit_price=entry_px),
                               OrderSpec(f"{self.ref}.STP", "SELL", 1, "STP",
                                         stop_price=self.stop_level)])
        except OrderRefused as exc:
            return run.retry("P7_REFUSED", f"the guard refused the bracket ({exc}); nothing was "
                             "sent")
        except PartialBracket as exc:
            ev["partial_bracket"] = redact_accounts(str(exc))
            self.ids_from_session()
            return run.end("P7_PARTIAL_BRACKET_PARENT_CANCEL_REQUESTED", "the bracket was "
                           f"accepted only in part ({ev['partial_bracket']}); the session asked "
                           "the entry's cancel; nothing was re-sent", verdict="FAILED", halt=True)
        except OrderOutcomeUnknown as exc:
            self.ids_from_session()
            return _ack_halt(run, exc, "the bracket")
        self.entry, self.stop = (x.order_id for x in snaps)
        ev["placed"] = [X._row(x) for x in snaps]
        ev["orders"] = {"entry": self.entry, "stop": self.stop}
        ack = X._callback_ack(s, [self.entry, self.stop])
        ev["callback_ack"] = {str(k): v for k, v in ack.items()}
        ev["working_order_messages"] = {str(k): X._wire_of(s, k)
                                        for k in (self.entry, self.stop)}
        if not all(r["ok"] for r in ack.values()):
            self.mark("bracket NOT acknowledged by callback")
            if self.abandon("P7_ACK_NOT_BY_CALLBACK", "the bracket was not acknowledged by "
                            f"callback ({ev['callback_ack']})"):
                return
            return self.fallback("P7_ACK_NOT_BY_CALLBACK", "the bracket was not acknowledged by "
                                 "callback, and the entry filled meanwhile")
        self.mark("bracket acknowledged")
        filled = _until(lambda: _filled(s, self.entry) >= 1, X.FILL_TIMEOUT_SECONDS)
        if not filled and self.abandon("P7_ENTRY_NOT_FILLED", f"the entry (BUY 1 at {entry_px}) "
                                       f"did not fill in {X.FILL_TIMEOUT_SECONDS:.0f} s"):
            return
        with s._cond:
            fe = next((e for e in s.order_events if e["order_id"] == self.entry
                       and e["event"] == "execDetails"), None) or next(
                (e for e in s.order_events if e["order_id"] == self.entry
                 and e["event"] == "orderStatus" and e.get("status") == "Filled"), None)
        self.fill_at = fe["mono"] if fe else time.monotonic()
        self.mark("entry filled", order_id=self.entry)
        if self.stop_fill():
            return self.fired("before the protection check")
        ok, got = self.protection(self.fill_at, self.fill_at + X.PROTECTION_SETTLE_SECONDS)
        ev["protection_after_fill"] = got
        if got.get("fired"):
            return self.fired("during the protection check")
        if not ok:
            return self.unprotected("P7_PROTECTION_UNCONFIRMED", got)
        self.mark("hold started")
        if self.hold():
            return self.fired("during the hold")
        self.mark("hold ended")
        ok, again = self.protection(time.monotonic() - 0.001,
                                    time.monotonic() + X.PROTECTION_SETTLE_SECONDS)
        ev["protection_after_hold"] = again
        if again.get("fired"):
            return self.fired("during the protection check after the hold")
        if not ok:
            return self.unprotected("P7_PROTECTION_LOST", again)
        self.move()

    def protection(self, since: float, deadline: float) -> tuple[bool, dict]:
        """READS ONLY until ``deadline``: the stop reported working by an orderStatus naming this
        client after ``since``; in the BROKER's open-orders answer working at its price,
        quantity 1, linked to the entry; the position read 1 = the experiment's own fills 1."""
        s, cid = self.s, self.s._cfg.client_id
        got: dict = {}
        while True:
            if self.stop_fill():
                return False, {**got, "fired": True}
            try:
                row = next((o for o in s.open_orders() if o.own and o.order_id == self.stop),
                           None)
                err = None
            except Exception as exc:  # noqa: BLE001 - a failed read shows nothing working
                row, err = None, redact_accounts(f"{type(exc).__name__}: {exc}")
            state = X._read_state(s)
            with s._cond:
                cbs = [{"status": e.get("status"), "at": e["at"],
                        "names_this_client": e.get("client_id") == cid,
                        "during_a_lookup": bool(e.get("lookup"))}
                       for e in s.order_events if e["order_id"] == self.stop
                       and e["event"] == "orderStatus" and e["mono"] >= since]
            want = self.moved_level or self.stop_level
            got = {"callback_working": any(c["names_this_client"] and c["status"] in WORKING_TEXT
                                           for c in cbs),
                   "callbacks": cbs[-5:], "open_orders_error": err,
                   "row": None if row is None else {
                       "status": row.status.value, "stop_price": str(row.stop_price),
                       "quantity": str(row.total_quantity), "parent_id": row.parent_id,
                       "from_broker": row.reason != X.LOCAL_ONLY},
                   "row_working": (row is not None and row.reason != X.LOCAL_ONLY
                                   and row.status in X.STOP_WORKING_STATUSES
                                   and row.stop_price == want and row.total_quantity == 1
                                   and row.parent_id == self.entry),
                   "position_read": state["position_read"], "own_fills": state["own_fills"],
                   "position_one": _position_ok(state, "1"),
                   "disagree": state["position_read"] is not None and not state["agree"],
                   "seconds_after_fill": round(self.held_seconds(), 3)}
            ok = got["callback_working"] and got["row_working"] and got["position_one"]
            if ok or time.monotonic() >= deadline:
                got["ok"] = ok
                return ok, got
            if _until(lambda: self.stop_fill() is not None, X.POLL_SECONDS):
                return False, {**got, "fired": True}

    def unprotected(self, result: str, got: dict) -> None:
        missing = [n for n, k in (("working by callback", "callback_working"),
                                  ("working in the broker's open orders", "row_working"),
                                  ("position read 1 = own fills 1", "position_one"))
                   if not got.get(k)]
        what = (f"the stop was not shown as the share's protection ({'; '.join(missing)}; "
                f"position read {got.get('position_read')}, own fills {got.get('own_fills')})")
        if got.get("disagree"):
            return self.run.end("P7_POSITION_DISAGREEMENT", what + "; nothing more was sent",
                                verdict="FAILED", halt=True)
        self.fallback(result, what)

    def hold(self) -> bool:
        """``HOLD_SECONDS`` sending nothing, looking at the stop's fill every ``WATCH_SECONDS``;
        P8 (when named): a position read every ``P8_INTERVAL_SECONDS``, each with its real-clock
        timing. True: the stop fired during the hold."""
        s = self.s
        t0 = time.monotonic()
        reads = self.p8["reads"]
        k = 0
        while True:
            if self.stop_fill():
                self.p8["ended_early"] = "the stop fired during the hold"
                return True
            now = time.monotonic()
            if now - t0 >= HOLD_SECONDS:
                return False
            if self.with_p8 and k < P8_READS and now >= t0 + k * P8_INTERVAL_SECONDS:
                issued = time.monotonic()
                wall = datetime.now(UTC).isoformat(timespec="microseconds")
                try:
                    rows = s.positions()
                    pos = sum((r.quantity for r in rows if r.con_id == s.contract.con_id),
                              Decimal(0))
                    implied = s._implied_position(s.contract.con_id)
                    err = None
                except Exception as exc:  # noqa: BLE001 - evidence: the read failed
                    pos = implied = None
                    err = redact_accounts(f"{type(exc).__name__}: {exc}")
                answered = time.monotonic()
                st = _status(s, self.stop)
                reads.append({"k": k, "scheduled_seconds": k * P8_INTERVAL_SECONDS,
                              "issued_seconds": round(issued - t0, 3),
                              "answered_seconds": round(answered - t0, 3),
                              "latency_seconds": round(answered - issued, 3), "issued_at": wall,
                              "seconds_after_fill": round(issued - (self.fill_at or issued), 3),
                              "position_read": None if pos is None else str(pos),
                              "own_fills": None if implied is None else str(implied),
                              "one_and_agree": pos == 1 and implied == 1, "error": err,
                              "stop_status": None if st is None else st.value})
                k += 1
                continue
            time.sleep(WATCH_SECONDS)

    def move(self) -> None:
        """The stop moved to one tick under a fresh bid (one amendment), then its fill awaited
        for ``FIRE_WAIT_SECONDS`` from the amendment's frame."""
        run, s, ev = self.run, self.s, self.ev
        if (self.held_seconds() + X.QUOTE_RETRY_SECONDS + ACK_SECONDS + FIRE_WAIT_SECONDS
                + _p7_fallback_seconds()) > TP.MAX_HOLD_SECONDS:
            return self.fallback("P7_HOLD_LIMIT", f"the share has been held "
                                 f"{self.held_seconds():.0f} s: no time left for the move within "
                                 f"{TP.MAX_HOLD_SECONDS} s")
        q, reads = _tlt_quote(s, stop=self.stop_fill)
        ev["move_quote_reads"] = reads
        if self.stop_fill():
            return self.fired("during the move's quote read")
        if q is None:
            return self.fallback("P7_MOVE_NO_QUOTE", "no LIVE TLT quote to move the stop from")
        tick = Decimal(str(s.contract.min_tick))
        level = X._tick_floor(q.bid - tick, tick)
        move = ev["move"] = {"bid": str(q.bid), "ask": str(q.ask), "level": str(level),
                             "from": str(self.stop_level), "wait_seconds": FIRE_WAIT_SECONDS}
        before = time.monotonic()
        outcome = "not sent: the stop already sits at or above one tick under the bid"
        if level > self.stop_level:
            self.mark("move sent", order_id=self.stop, level=str(level))
            try:
                run.modify(self.stop, stop_price=level)
                outcome = "applied"
                self.moved_level = level
            except AmendRejected as exc:
                outcome, move["error"] = "rejected", redact_accounts(str(exc))
            except OrderRefused as exc:
                outcome, move["error"] = "refused", redact_accounts(str(exc))
            except OrderOutcomeUnknown as exc:
                outcome, move["error"] = "unknown", redact_accounts(str(exc))
            except Exception:
                if self.stop_fill():  # the stop sold the share before or during the amendment
                    move["outcome"] = "the stop filled; the amendment raised"
                    return self.fired("at the move")
                raise
        move["outcome"] = outcome
        sent = _sent_mono(s, self.stop)
        t_send = sent if sent is not None and sent >= before else before
        move["sent_seconds_after_fill"] = round(t_send - (self.fill_at or t_send), 3)
        if outcome == "applied":
            with s._cond:
                echo = next((e for e in s.order_events if e["order_id"] == self.stop
                             and e["event"] == "openOrder" and e["mono"] >= t_send), None)
            move["acknowledged_seconds_after_send"] = (None if echo is None
                                                       else round(echo["mono"] - t_send, 3))
            self.mark("move acknowledged (echo of the new stop price)")
        if outcome in ("rejected", "refused") and not self.stop_fill():
            return self.fallback("P7_MOVE_REJECTED" if outcome == "rejected" else
                                 "P7_MOVE_REFUSED", f"the stop's move to {level} was {outcome} "
                                 f"({move.get('error')}); the stop stands at {self.stop_level}")
        fired = _until(lambda: self.stop_fill() is not None, max(
            t_send + FIRE_WAIT_SECONDS - time.monotonic(), 0.0))
        if fired:
            return self.fired("after the move")
        if outcome == "unknown":
            return run.end("P7_MOVE_OUTCOME_UNKNOWN", f"the stop's move to {level} was not "
                           "acknowledged and no fill was reported in "
                           f"{FIRE_WAIT_SECONDS:.0f} s; nothing was re-sent", verdict="FAILED",
                           halt=True)
        self.fallback("P7_STOP_DID_NOT_FIRE", f"the stop (moved to {level}) did not fire within "
                      f"{FIRE_WAIT_SECONDS:.0f} s")

    def fired(self, when: str) -> None:
        """The stop sold the share: the reconciliation, reads only, retried up to
        ``X.RECONCILE_SETTLE_SECONDS``: position read 0 = own fills 0, nothing of this client
        working in the broker's answer, the executions with their prices, the completed rows."""
        run, s, ev = self.run, self.s, self.ev
        self.mark("stop fill reported", order_id=self.stop, when=when)
        with s._cond:
            fe = next((e for e in s.order_events if e["order_id"] == self.stop
                       and e["event"] == "execDetails"), None)
            # the stop's own PLACE_ORDER frames: its placement with the entry, then the move
            moves = sum(1 for e in s.order_events if e["order_id"] == self.stop
                        and e["event"] == "SENT_PLACE") - 1
        move = ev.get("move") or {}
        sent = _sent_mono(s, self.stop) if moves > 0 else None
        fire = ev["fire"] = {
            "when": when, "fill_at": None if fe is None else fe["at"],
            "fill_seconds_after_move": None if fe is None or sent is None
            else round(fe["mono"] - sent, 3),
            "held_seconds": round(self.held_seconds(), 3), "move": move.get("outcome")}
        deadline = time.monotonic() + X.RECONCILE_SETTLE_SECONDS
        while True:
            state = X._read_state(s)
            if _flat_clear(state) or time.monotonic() >= deadline:
                break
            time.sleep(X.POLL_SECONDS)
        look = _lookups(s)
        done = {r["order_id"]: r["raw_status"] for r in look["completed_orders"].get("rows", [])
                if r["own"]}
        execs = [r for r in look["executions"].get("rows", []) if r["experiment_prefix"]]
        sold = next((r for r in execs if r["order_id"] == self.stop and r["side"] == "SELL"),
                    None)
        bought = next((r for r in execs if r["order_id"] == self.entry and r["side"] == "BUY"),
                      None)
        fire.update(stop_execution=sold, entry_execution=bought,
                    completed={str(k): done.get(k) for k in (self.entry, self.stop)},
                    reconcile={"position_read": state["position_read"],
                               "own_fills": state["own_fills"],
                               "own_working": state["own_working"], "clean": _flat_clear(state)})
        want = run.start_count + 2 + max(moves, 0)
        clean = (_flat_clear(state) and sold is not None and bought is not None
                 and done.get(self.entry) == "Filled" and done.get(self.stop) == "Filled"
                 and s.submissions_used == want)
        proof = {"fire": fire, "timeline": self.timeline, "p8": self.p8}
        if clean:
            return run.end("P7_PASSED", "", verdict="SHOWN", passed=True, proof=proof)
        run.end("P7_NOT_CLEAN", f"the stop fired ({when}), but the reconciliation is not clean "
                f"({fire['reconcile']}, completed {fire['completed']}, submissions "
                f"{s.submissions_used}, a pass uses {want})", verdict="FAILED", proof=proof)

    def abandon(self, result: str, what: str) -> bool:
        """Before the entry filled: the entry cancelled (its stop with it, by TWS, or by this
        runner), every cancel confirmed by a read. True: ended here. False: the entry filled
        meanwhile (the share is held with its stop)."""
        s = self.s
        try:
            s.cancel(self.entry)
        except Exception as exc:  # noqa: BLE001 - the reads decide
            self.ev.setdefault("cancel_errors", []).append(redact_accounts(str(exc)))
        if _filled(s, self.entry) > 0:
            return False
        if _status(s, self.entry) not in (OrderStatus.CANCELLED, OrderStatus.API_CANCELLED):
            self.run.end("P7_ENTRY_NOT_CONFIRMED_CANCELLED", f"{what}; the entry's cancel was not "
                         "confirmed; its stop was left alone", verdict="FAILED", halt=True)
            return True
        _until(lambda: _status(s, self.stop) in FINAL_STATUSES, 2.0)
        if _status(s, self.stop) not in FINAL_STATUSES:
            try:
                s.cancel(self.stop)
            except Exception as exc:  # noqa: BLE001 - the reads decide
                self.ev.setdefault("cancel_errors", []).append(redact_accounts(str(exc)))
        if _filled(s, self.entry) > 0:
            return False
        confirmed, _, as_read = _cancelled_confirmed(s, (self.entry, self.stop))
        self.ev["orders_as_read"] = {str(k): v for k, v in as_read.items()}
        if not confirmed:
            text = "; ".join(X._as_read_text(k, v) for k, v in as_read.items())
            self.run.end("P7_CANCEL_NOT_CONFIRMED_BY_READ", f"{what}; after the cancels the read "
                         f"shows {text}; nothing was re-sent", verdict="FAILED", halt=True)
            return True
        self.run.end(result, f"{what}; the entry and its stop are cancelled (confirmed by a read)",
                     verdict="NOT SHOWN" if result == "P7_ENTRY_NOT_FILLED" else "FAILED")
        return True

    def fallback(self, result: str, what: str) -> None:
        """Never a pass. ONE close attempt: a usable quote read FIRST while the stop works (none:
        a halt, the stop left working); the stop cancelled and confirmed by a read; SELL 1 LMT at
        that bid for ``X.CLOSE_WAIT_SECONDS``; filled: flat, the ending ``result`` (NOT SHOWN).
        Unfilled: the close cancelled and confirmed, the stop placed again at its first level
        (never above the market) and confirmed working; then a HALT: the share is held with it."""
        run, s, ev = self.run, self.s, self.ev
        fb = ev["fallback"] = {"why": result}
        q, reads = _tlt_quote(s, stop=self.stop_fill)
        fb["quote_reads"] = reads
        if self.stop_fill():
            return self.fired("during the fallback's quote read")
        if q is None:
            return run.end("P7_CLOSE_NO_QUOTE", f"{what}; then no LIVE TLT quote for a close: "
                           "nothing was cancelled, the stop was left working; the share is "
                           "HELD", verdict="FAILED", halt=True)
        try:
            s.cancel(self.stop)
        except Exception as exc:  # noqa: BLE001 - the reads decide
            fb.setdefault("cancel_errors", []).append(redact_accounts(str(exc)))
        if self.stop_fill():
            return self.fired("as its cancel was sent")
        confirmed, _, as_read = _cancelled_confirmed(s, (self.stop,))
        fb["stop_as_read"] = as_read.get(self.stop)
        if self.stop_fill():
            return self.fired("as its cancel was confirmed")
        if not confirmed:
            return run.end("P7_STOP_CANCEL_NOT_CONFIRMED", f"{what}; the stop's cancel was not "
                           f"confirmed ({X._as_read_text(self.stop, as_read[self.stop])}): the "
                           "stop MAY STILL WORK, or the share may be UNPROTECTED; nothing more "
                           "was sent", verdict="FAILED", halt=True)
        self.mark("stop cancelled (confirmed); close sent", limit=str(q.bid))
        fb["limit"] = str(q.bid)
        try:
            snap = run.place([OrderSpec(f"{self.ref}.CLOSE", "SELL", 1, "LMT",
                                        limit_price=q.bid)])[0]
        except OrderRefused as exc:
            fb["close"] = f"refused: {exc}"
            return self.restore(result, f"{what}; the close was refused ({exc})",
                                "P7_CLOSE_REFUSED")
        except OrderOutcomeUnknown as exc:
            self.ids_from_session()
            fb["close"] = "unknown"
            return run.end("P7_CLOSE_OUTCOME_UNKNOWN", f"{what}; the closing limit (SELL 1 at "
                           f"{q.bid}) was not acknowledged ({exc}): it MAY STILL BE WORKING OR MAY "
                           "HAVE FILLED; nothing more was sent and the stop was NOT placed again",
                           verdict="FAILED", halt=True)
        self.close = snap.order_id
        if snap.status == OrderStatus.REJECTED:
            fb["close"] = "rejected"
            return self.restore(result, f"{what}; the broker rejected the close",
                                "P7_CLOSE_REJECTED")
        _until(lambda: _filled(s, self.close) >= 1, X.CLOSE_WAIT_SECONDS)
        if _filled(s, self.close) < 1:
            try:
                s.cancel(self.close)
            except Exception as exc:  # noqa: BLE001 - the reads decide
                fb.setdefault("cancel_errors", []).append(redact_accounts(str(exc)))
            if _filled(s, self.close) < 1:
                confirmed, _, as_read = _cancelled_confirmed(s, (self.close,))
                fb["close_as_read"] = as_read.get(self.close)
                if _filled(s, self.close) < 1:
                    if not confirmed:
                        return run.end("P7_CLOSE_OUTCOME_UNKNOWN", f"{what}; the closing limit "
                                       f"(order {self.close}) could not be confirmed cancelled: "
                                       "it MAY STILL BE WORKING OR MAY HAVE FILLED; nothing more "
                                       "was sent", verdict="FAILED", halt=True)
                    fb["close"] = "cancelled unfilled"
                    return self.restore(result, f"{what}; the closing limit at {q.bid} did not "
                                        f"fill in {X.CLOSE_WAIT_SECONDS:.0f} s",
                                        "P7_CLOSE_NOT_FILLED")
        fb["close"] = "filled"
        self.mark("close filled", order_id=self.close)
        run.end(result, f"{what}; the share was closed by the fallback limit at {q.bid}",
                verdict="NOT SHOWN", proof={"fallback": fb, "timeline": self.timeline,
                                            "p8": self.p8})

    def restore(self, result: str, what: str, code: str) -> None:
        """The stop placed again (a NEW SELL 1 STP, no parent) at its FIRST level, confirmed
        working by the broker's answer within ``X.PROTECTION_SETTLE_SECONDS``; then a HALT: the
        share is held with it, the owner closes it by hand."""
        run, s, ev = self.run, self.s, self.ev
        try:
            snap = run.place([OrderSpec(f"{self.ref}.STP2", "SELL", 1, "STP",
                                        stop_price=self.stop_level)])[0]
        except (OrderRefused, OrderOutcomeUnknown) as exc:
            self.ids_from_session()
            ev["fallback"]["restore_error"] = redact_accounts(f"{type(exc).__name__}: {exc}")
            return run.end("P7_PROTECTION_NOT_RESTORED", f"{what}; SHARE POSSIBLY UNPROTECTED: "
                           f"the stop could not be placed again ({ev['fallback']['restore_error']})"
                           "; nothing more was sent", verdict="FAILED", halt=True)
        self.restored = snap.order_id

        def working() -> bool:
            try:
                row = next((o for o in s.open_orders() if o.own
                            and o.order_id == self.restored), None)
            except Exception:  # noqa: BLE001 - not shown working
                return False
            return (row is not None and row.reason != X.LOCAL_ONLY
                    and row.status in X.STOP_WORKING_STATUSES)

        ok = _until(working, X.PROTECTION_SETTLE_SECONDS)
        ev["fallback"]["restored"] = {"order_id": self.restored, "level": str(self.stop_level),
                                      "working": ok}
        if not ok:
            return run.end("P7_PROTECTION_NOT_RESTORED", f"{what}; SHARE POSSIBLY UNPROTECTED: "
                           f"the stop placed again (order {self.restored}) was not shown working "
                           f"within {X.PROTECTION_SETTLE_SECONDS:.0f} s; nothing more was sent",
                           verdict="FAILED", halt=True)
        run.end(code, f"{what}; the stop was placed again at {self.stop_level} (order "
                f"{self.restored}, working as read): the share is HELD with it; close it by hand "
                "now (step 3)", verdict="FAILED" if code != "P7_CLOSE_NOT_FILLED" else "NOT SHOWN",
                halt=True)


def p7(run: _Run) -> None:
    s = run.connect()
    why = run.before_orders(s)
    if why:
        return run.retry("P7_PRECAUTIONS_UNCHECKED" if run.ev.get("precautions_unchecked") else
                         "P7_TOO_LATE" if run.ev.get("too_late") else "P7_REFUSED", why)
    _P7(run, "P8" in run.plan).steps()


def p8_evidence(p7ev: dict) -> dict:
    """P8's own evidence, from the hold of the P7 run it lived in."""
    p8 = p7ev.get("p8") or {}
    reads = p8.get("reads") or []
    if not reads:
        verdict, why = "NOT SHOWN", (p8.get("ended_early") or "P7 did not reach its hold")
    else:
        ok = (len(reads) == P8_READS and all(r["one_and_agree"] and not r["error"]
                                              for r in reads)
              and all(abs(r["issued_seconds"] - r["scheduled_seconds"]) <= P8_TOLERANCE_SECONDS
                      for r in reads))
        verdict = "SHOWN" if ok else ("NOT SHOWN" if p8.get("ended_early") else "FAILED")
        why = "" if ok else (p8.get("ended_early") or "a read failed, disagreed or was late")
    return {"step": "P8", "probe": "P8", "inside": "P7", "verdict": verdict,
            "passed": verdict == "SHOWN", "halt": False, "retryable": False,
            "result": "P8_PASSED" if verdict == "SHOWN" else f"P8_{verdict.replace(' ', '_')}",
            "why_failed": why or None, "proof": {"reads": reads, "p7_result": p7ev.get("result")}}


# --- abort --------------------------------------------------------------------------------------
def abort(run: _Run) -> None:
    """Re-read the position and the session's own fills FIRST. When they agree on flat (or on a
    short: a stop could only deepen it) every working order of this client is cancelled by its
    own id (children first); otherwise (a share held, a disagreement, a failed read) never a
    protective SELL STP nor the parent of one: only the other orders. A failed read of the open
    orders is a HALT that cancels nothing. Never a global cancel; works with the journal
    unknown."""
    ev = run.ev
    s = run.connect()
    state = ev["state"] = X._position_state(s)
    flat = state["agree"] and Decimal(state["held"]) <= 0 and state["own_working"] is not None
    ev["flat"] = flat
    try:
        mine = [o for o in s.open_orders() if o.own]
    except Exception as exc:  # noqa: BLE001 - a failed read is a halt, never a bare error
        why = redact_accounts(f"{type(exc).__name__}: {exc}")
        ev.update(passed=False, halt=True, verdict="FAILED", result="ABORT_ORDERS_NOT_READ",
                  why_failed=_halt_text("ABORT_ORDERS_NOT_READ", f"abort could not read this "
                                        f"client's working orders ({why}), so it cancelled "
                                        "nothing", state))
        return
    ev["found"] = [X._row(o) for o in mine]

    def protective(o) -> bool:
        return o.action == "SELL" and o.order_type == "STP"

    guarded = {o.parent_id for o in mine if protective(o) and o.parent_id}
    targets = mine if flat else [o for o in mine if not protective(o)
                                 and o.order_id not in guarded]
    ev["left_working"] = [X._row(o) for o in mine if o not in targets]
    ev["cancels_requested"], ev["cancel_errors"] = [], []
    for o in sorted(targets, key=lambda o: (o.parent_id == 0, o.order_id)):
        if _status(s, o.order_id) in FINAL_STATUSES:
            continue
        try:
            ev["cancels_requested"].append(X._row(s.cancel(o.order_id)))
        except Exception as exc:  # noqa: BLE001 - reported, the next one is still tried
            ev["cancel_errors"].append({"order_id": o.order_id,
                                        "error": redact_accounts(str(exc))})
    time.sleep(X.READ_BACK_WAIT_SECONDS)
    after = ev["after"] = _lookups(s)
    remaining = [r for r in after["open_orders"].get("rows", []) if r["own"]]
    still = {r["order_id"] for r in remaining}
    done = {r["order_id"]: r["raw_status"] for r in after["completed_orders"].get("rows", [])
            if r["own"]}
    reads_ok = after["open_orders"].get("completed") and after["completed_orders"].get("completed")
    ev["cancels_confirmed"] = [r for r in ev["cancels_requested"] if reads_ok
                               and r["order_id"] not in still
                               and done.get(r["order_id"]) in X.CANCELLED_TEXT]
    confirmed = {r["order_id"] for r in ev["cancels_confirmed"]}
    ev["cancels_unconfirmed"] = [r for r in ev["cancels_requested"]
                                 if r["order_id"] not in confirmed]
    now = ev["state_after"] = X._position_state(s)
    if flat and Decimal(state["held"]) == 0:
        ev.update(passed=bool(after["open_orders"]["completed"]) and not remaining,
                  verdict="SHOWN", halt=False, result="ABORT_DONE")
        if not ev["passed"]:
            ev["result"] = "ABORT_NOT_FLAT_NO_STOP"
            ev["why_failed"] = _halt_text("ABORT_NOT_FLAT_NO_STOP", "abort read the account flat, "
                                          f"but orders of this client remain ({sorted(still)})",
                                          now)
        return
    kept = [r["order_id"] for r in ev["left_working"]]
    result = ("ABORT_SHORT_POSITION" if flat else
              "ABORT_STOP_LEFT_WORKING" if kept else "ABORT_NOT_FLAT_NO_STOP")
    n_req, n_ok = len(ev["cancels_requested"]), len(ev["cancels_confirmed"])
    what = (f"this script does not read the account flat (or reads it short), so abort left "
            f"this client's stop(s) {kept} as they are; it asked TWS to cancel {n_req} other "
            f"order(s), {n_ok} confirmed cancelled by a later read")
    if ev["cancels_unconfirmed"]:
        what += "; NOT confirmed: " + ", ".join(f"order {r['order_id']}"
                                                for r in ev["cancels_unconfirmed"])
    ev.update(passed=False, verdict="FAILED", halt=True, result=result,
              why_failed=_halt_text(result, what, now))


# --- the runner ---------------------------------------------------------------------------------
_PROBES = {"P1": p1, "P2": p2, "P3": p3, "P5": p5, "P6": p6, "P7": p7, "P9": p9,
           "P4": lambda run: p4(run), P4_SECOND: lambda run: p4(run, second=True),
           TP.SESSION_REFUSAL: session_refusal, TP.SESSION_LOOKUPS: session_lookups}


def table(cfg: PaperOrderConfig, day: date, plan: tuple[str, ...],
          current: dict[str, dict] | None = None) -> list[dict]:
    """The probes of the plan: SHOWN, NOT SHOWN or FAILED, each with the fields that prove it
    (P4 after both its reads; P9 with its two lines)."""
    current = current or {}

    def get(name: str) -> dict | None:
        return current.get(name) or _read_json(evidence_path(cfg, day, name))

    rows = []
    for p in plan:
        ev = get(p)
        row = {"probe": p, "question": TP.PROBES[p].question}
        if ev is None:
            row.update(verdict="NOT SHOWN", result=None, proof={"why": "not run"})
        elif ev.get("retryable"):
            row.update(verdict="NOT SHOWN", result=ev.get("result"),
                       proof={"why": "nothing was sent; it may run again"})
        else:
            row.update(verdict=ev.get("verdict"), result=ev.get("result"),
                       proof=ev.get("proof"), halt=bool(ev.get("halt")))
        if p == "P4" and ev is not None and not ev.get("retryable"):
            second = get(P4_SECOND)
            if second is None:
                row.update(verdict="NOT SHOWN" if ev.get("passed") else "FAILED",
                           second_read="not made yet (due an hour after the first)")
            else:
                row.update(verdict=second.get("verdict"), result=second.get("result"),
                           proof=second.get("proof"))
        if p == "P9" and ev is not None and ev.get("p9_lines"):
            row["lines"] = {k: v["answer"] for k, v in ev["p9_lines"].items()}
        rows.append(row)
    return rows


def _write(cfg: PaperOrderConfig, day: date, step: str, ev: dict) -> Path:
    d = evidence_dir(cfg, day)
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = evidence_path(cfg, day, step)
    text = redact_accounts(json.dumps(ev, indent=2, sort_keys=True, default=str))
    if path.exists():  # an earlier attempt is kept, never overwritten
        path.rename(d / f"{step}.attempt-{datetime.now(UTC):%Y%m%dT%H%M%S%fZ}.json")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    return path


def _marker(cfg: PaperOrderConfig, day: date, step: str) -> Path:
    d = evidence_dir(cfg, day)
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = d / f"{step}.running"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise StepRefused(f"{step} is already running (or ended without its evidence)") from None
    os.write(fd, datetime.now(UTC).isoformat().encode())
    os.close(fd)
    return path


def run_step(step: str, config_path: str | os.PathLike | None, *, session_date: str,
             probes: str) -> tuple[dict, Path]:
    """Run ONE step of today's session, write its evidence (always: an exception or an
    interruption included, before the interruption propagates), return (evidence, path).
    ``StepRefused`` (nothing connected, nothing sent) when the step may not run now."""
    cfg = load_order_config(config_path)
    if not cfg.experiment.daily:
        raise StepRefused(f"{step}: {cfg.experiment.name} is not the repeatable session type")
    try:
        day = TP.parse_session_date(session_date)
        plan = TP.parse_probes(probes)
    except TP.PlanRefused as exc:
        raise StepRefused(str(exc)) from None
    used = _require_plan(cfg, day, plan)
    name = _check_step(cfg, day, plan, step)
    marker = _marker(cfg, day, name)
    ev: dict = {"step": name, "session_type": cfg.experiment.name,
                "session": session_name(cfg, day), "session_date": day.isoformat(),
                "plan": list(plan), "account_masked": cfg.connection.masked_account(),
                "started_at": datetime.now(UTC).isoformat(), "passed": False,
                "submissions_before": used}
    if name in TP.PROBES or name == P4_SECOND:
        probe = "P4" if name == P4_SECOND else name
        ev.update(probe=probe, question=TP.PROBES[probe].question,
                  worst_case=TP.PROBES[probe].worst_case)
    run = _Run(cfg, day, plan, name, ev)
    extra: dict[str, dict] = {}
    try:
        _guarded(run, _PROBES[name])
    finally:
        ev["submissions_after"] = _journal(cfg, day)[1]
        ev["finished_at"] = datetime.now(UTC).isoformat()
        if name == "P7" and not ev.get("retryable") and "P8" in plan:
            extra["P8"] = p8_evidence(ev)
        ev["probe_table"] = table(cfg, day, plan, {name: ev, **extra})
        try:
            for k, v in extra.items():
                v["probe_table"] = ev["probe_table"]
                _write(cfg, day, k, v)
            try:
                path = _write(cfg, day, name, ev)
            except (TypeError, ValueError) as exc:  # the diagnostics never cost the evidence
                for key in ("session_diagnostics", "session_diagnostics_all"):
                    ev.pop(key, None)
                ev["diagnostics_error"] = redact_accounts(f"{type(exc).__name__}: {exc}")
                path = _write(cfg, day, name, ev)
            marker.unlink()  # only once the evidence is written: else the session stays ENDED
        except Exception as exc:  # said on stderr, re-raised; the marker ends the session
            print("the evidence could not be written: " + redact_accounts(
                f"{type(exc).__name__}: {exc}"), file=sys.stderr, flush=True)
            raise
    return ev, path


def run_abort(config_path: str | os.PathLike | None) -> tuple[dict, Path]:
    """``abort`` of TODAY's session (the order session's own date): no plan needed."""
    cfg = load_order_config(config_path)
    if not cfg.experiment.daily:
        raise StepRefused(f"{cfg.experiment.name} is not the repeatable session type")
    day = today_new_york()
    ev: dict = {"step": "abort", "session_type": cfg.experiment.name,
                "session": session_name(cfg, day), "session_date": day.isoformat(),
                "account_masked": cfg.connection.masked_account(),
                "started_at": datetime.now(UTC).isoformat(), "passed": False}
    run = _Run(cfg, day, (), "abort", ev)
    try:
        _guarded(run, abort)
    finally:
        ev["finished_at"] = datetime.now(UTC).isoformat()
        path = _write(cfg, day, "abort", ev)
    return ev, path
