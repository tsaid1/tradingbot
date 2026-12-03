"""The runtime's paper PORTFOLIO session (``paper-portfolio-1``, DECIDED 80; NOT authorized to run).

Mode "paper" runs this experiment INSTEAD of ``paper-runtime-1`` when the private order config names
it (``runtime.paper.build_broker``). The service, the interpreter, the mapping policy, the gateway
and the execution core are the same; this module adds, for that experiment only:

* THE SIZER (``size_openings``), between the mapping policy and the gateway: every OPEN and ADD of
  a route family is sized from the BROKER'S OWN balance, read once for the post (never a number in
  a config), by the experiment's one rule (the binding's ``size_idea``: risk, the idea's notional,
  the contract's, everything held, each a share of the balance; whole units rounded down). The
  family's terms for the decision then carry exactly that size, so the gateway approves and the
  core sends that size or nothing; the binding refuses any BUY whose size the sizer did not decide
  for its reference. A size of zero, a balance that cannot be read or is out of the campaign's
  tolerance, or a stop that is not below the entry: the action is HELD with its own code (the
  gateway holds an action carrying a mark), nothing sent;
* THE HALT OF NEW EXPOSURE (DECIDED 89, point 4; ``exposure_problem``, ``refresh_exposure_halt``):
  while any held idea's protection is not confirmed by the broker's listing, no opening and no
  addition in any idea (the sizer holds them; the binding asks again before every BUY); journaled,
  alerted with what is held and what is missing, lifted by the listing;
* the anchored entry's limits for the binding's send deadline (``anchor_limits``);
* the evidence the round-trip count reads (``record_reconciliation``) and the count itself
  (``count_round_trips``; ``scripts/paper_portfolio_count.py`` prints it: counts only, no level, no
  account).

It never names the order module: what it needs of the experiment (its rules, the balance, the
sizing rule) it reads from the binding the assembly built.
"""
from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from tradingbot.event_models import ParsedPost
from tradingbot.execution.broker import OrderSide, OrderStatus
from tradingbot.execution.coordinator import order_ref_for
from tradingbot.models import Action
from tradingbot.runtime import notify as N

SIZED = "PAPER_PORTFOLIO_SIZED"
SIZE_HELD = "PAPER_PORTFOLIO_SIZE_HELD"
RECONCILED = "PAPER_PORTFOLIO_RECONCILED"
# Held-action codes of the sizer (the gateway holds an action carrying them).
SIZE_ZERO = "PORTFOLIO_SIZE_ZERO"
RISK_UNDEFINED = "PORTFOLIO_RISK_UNDEFINED"
NO_ROUTE = "PORTFOLIO_NO_ROUTE"
QUOTE_FOR_SIZE = "PORTFOLIO_NO_LIVE_QUOTE_TO_SIZE"
# THE HALT OF NEW EXPOSURE (DECIDED 89, point 4): its code, its journal events, its alert, and the
# core's exceptions that leave an idea's STOP unconfirmed while open. The protection that must be
# there is the stop; a target that is missing (recorded by the core as not replaced, or not listed)
# does not hold the halt: it is alerted on its own (``TARGET_ALERT``).
EXPOSURE_HALT = "PORTFOLIO_PROTECTION_UNCONFIRMED"
EXPOSURE_HALTED = "PAPER_PORTFOLIO_EXPOSURE_HALTED"
EXPOSURE_LIFTED = "PAPER_PORTFOLIO_EXPOSURE_LIFTED"
EXPOSURE_KEY = "paper_portfolio_exposure_halt"
EXPOSURE_ALERT = "PORTFOLIO:EXPOSURE_HALT"  # outside "PAPER:" (swept by the paper alerts)
PROTECTION_EXCEPTIONS = frozenset({"UNPROTECTED_POSITION", "PROTECTION_UNVERIFIED",
                                   # an exit of the idea of unknown outcome, or whose cancel is not
                                   # confirmed: it may have sold or may still sell; never confirmed
                                   "EXIT_OUTCOME_UNKNOWN", "EXIT_CANCEL_UNCONFIRMED"})
TARGET_NOT_REPLACED = "PROTECTIVE_TARGET_NOT_REPLACED"  # the core's record of a target not given back
TARGET_ALERT = "PORTFOLIO:TARGET_MISSING"
# DECIDED 94: a stop the binding kept because the quote was stale immediately before its cancel
STOP_KEPT = "PAPER_PORTFOLIO_STOP_KEPT_QUOTE_STALE"
STOP_KEPT_KEY = "paper_portfolio_stops_kept"
# The reconciliation's kinds that say the ledger holds what the broker does not (the count's
# "disagrees": an idea ended outside the bot, a sale by hand say, which nothing in paper mode settles).
LEDGER_ABOVE_BROKER = frozenset({"LEDGER_POSITION_MISSING_AT_BROKER", "QUANTITY_MISMATCH"})
# The campaign's target (the owner's words, DECIDED 80) and the owner's four kinds.
TARGET_ROUND_TRIPS = 36
KINDS = ("overlapping", "reduction", "amendment", "reconnect")


def _dec(value) -> Decimal | None:
    try:
        d = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return d if d.is_finite() else None


def anchor_limits(mapping, refused) -> dict[str, float]:
    """The anchored entry's limits of the portfolio mapping's route family (phase 1: exactly one,
    anchored by its own execution quote): its signal's age and its quote's age. ``refused``: the
    exception class to raise otherwise."""
    anchors = [e.entry_anchor for e in mapping.entries.values()
               if getattr(e, "entry_anchor", None) is not None]
    if len(anchors) != 1:
        raise refused("the portfolio mapping must anchor exactly one family (phase 1)")
    a = anchors[0]
    return {"signal": float(a.max_signal_age_seconds), "quote": float(a.max_quote_age_seconds)}


def hand_close_limit(broker, coordinator) -> None:
    """At start (``runtime.paper.hand_limits``): the close's quote-age limit and its clock, for the
    binding's check immediately before a stop's cancel (DECIDED 94). The core's OWN policy object
    and clock, never a copy: the binding reads ``policy.max_quote_age_seconds`` when it checks, so
    the two checks always judge against the same value with the same clock."""
    broker.close_policy = coordinator.policy
    broker.close_clock = coordinator.clock
    broker.idea_flat = lambda ref: idea_flat(coordinator, ref)


def idea_flat(coordinator, order_ref: str) -> bool:
    """Whether the protective order ``order_ref`` belongs to an idea the execution core's ledger
    holds nothing of (its stop, target or backstop): the core cancels such an order as
    housekeeping, never to make room for an exit (the independent review, section 5: no check of
    the exit applies to it). An order of no known idea: False (judged as before)."""
    for p in coordinator.store.positions():
        if order_ref in (p.stop_ref, p.target_ref, p.backstop_ref):
            return p.quantity == 0
    return False


def _held(action, code: str):
    return action.model_copy(update={"ambiguities": [*action.ambiguities, code]})


def size_openings(service, post, mapped: ParsedPost, decisions, quotes, now: datetime):
    """Size every OPEN and ADD of the post (module doc). Returns the post's actions (a refused one
    carrying its code) and the quotes (a sized family's terms carrying the size)."""
    broker = service.broker
    rules = broker.portfolio_rules
    by_id = {d.action_id: d for d in decisions}
    wanted = [a for a in mapped.actions if a.action in (Action.OPEN, Action.ADD)
              and a.instrument is not None and getattr(by_id.get(a.action_id), "status", None)
              == "SUPPORTED"]
    if not wanted:
        return mapped, quotes
    # THE HALT OF NEW EXPOSURE (DECIDED 89, point 4): while any held idea's protection is not
    # confirmed, every opening and addition of the post is held with its code, nothing sent
    broker.exposure_check = lambda: exposure_problem(service)
    halt = exposure_problem(service)
    balance, problem = broker.opening_balance()
    if halt:
        problem = halt
    held_codes: dict[str, str] = {}
    sized: dict[str, list[tuple[str, int, int, dict]]] = defaultdict(list)
    positions = open_buys = None
    for a in wanted:
        d = by_id[a.action_id]
        key = a.instrument.quote_key
        q = quotes.get(key)
        terms = getattr(q, "terms", None)
        if d.family not in rules.routes:
            held_codes[a.action_id] = NO_ROUTE
            continue
        if problem:
            held_codes[a.action_id] = problem.split(":", 1)[0]
            continue
        ask = None if q is None else _dec(q.ask)
        if terms is None or q.quality != "LIVE" or ask is None or ask <= 0:
            held_codes[a.action_id] = QUOTE_FOR_SIZE
            continue
        stated = _dec(a.entry_reference)
        entry = max(ask, stated) if stated is not None else ask  # the limit is never above this
        idea_held, idea_avg, stop = 0, None, _dec(a.stop_price)
        if a.action == Action.ADD:
            pos = service.coordinator.store.position(a.idea_reference or "")
            if pos is not None:
                idea_held, idea_avg, stop = pos.quantity, _dec(pos.avg_price), _dec(pos.stop_price)
        if positions is None:  # one read of each for the post
            positions = broker.positions()
            open_buys = [o for o in broker.open_orders() if o.side.value == "BUY"]
        contract = sum((p.quantity for p in positions if p.contract.symbol == terms.execution_symbol),
                       0) * ask
        contract += sum((o.remaining * (o.limit_price or ask) for o in open_buys
                         if o.contract.symbol == terms.execution_symbol), Decimal(0))
        gross = sum((abs(p.quantity) * (ask if p.contract.symbol == terms.execution_symbol
                                        else (p.avg_cost or Decimal(0)) * p.contract.multiplier)
                     for p in positions), Decimal(0))
        planned = sum((u for _, u, _, _ in sized.get(key, [])), 0) * entry  # earlier, this post
        try:
            units, bounds = broker.size_idea(
                balance=balance, entry=entry, stop=stop if stop is not None else entry,
                multiplier=terms.multiplier, idea_held=idea_held, idea_avg=idea_avg,
                contract_notional=contract + planned, gross_notional=gross + planned,
                other_cap=service.config.policy.max_notional_usd)
        except ValueError:
            held_codes[a.action_id] = RISK_UNDEFINED
            continue
        if units <= 0:
            held_codes[a.action_id] = SIZE_ZERO
            continue
        binding = min(bounds, key=lambda k: bounds[k])
        sized[key].append((a.action_id, units, idea_held,
                           {"action": a.action.value, "bounds": bounds, "binding": binding}))
    actions = []
    for a in mapped.actions:
        code = held_codes.get(a.action_id)
        actions.append(_held(a, code) if code else a)
        if code:
            service.store.event(now, SIZE_HELD, action_id=a.action_id, action=a.action.value,
                                code=code, source_id=post.source_id)
    quotes = dict(quotes)
    for key, rows in sized.items():
        units = min(u for _, u, _, _ in rows)  # one family's terms per post: the smallest
        q = quotes[key]
        # the gateway judges an addition on the idea's total: what it holds plus these units
        quotes[key] = q.model_copy(update={"terms": q.terms.model_copy(update={
            "units_per_signal": units, "max_units": max(h for _, _, h, _ in rows) + units,
            "max_notional": rules.idea_notional_fraction * balance})})
        for action_id, _, _, report in rows:
            ref = order_ref_for(post.source_id, post.revision, action_id)
            evidence = {"action_id": action_id, "family": q.terms.family, **report}
            broker.record_size(ref, units, evidence)
            service.store.event(now, SIZED, order_ref=ref, units=units, **evidence)
    return ParsedPost(actions=actions, summary=mapped.summary), quotes


def record_reconciliation(service, rec, now: datetime) -> None:
    """The round-trip count's evidence: the reconciliation's result and the ledger per contract,
    journaled when it changes (so the journal grows with changes, not with cycles). Then THE HALT
    OF NEW EXPOSURE is brought up to the broker's listing (``refresh_exposure_halt``)."""
    ledger: dict[str, int] = defaultdict(int)
    for p in service.coordinator.ledger():
        ledger[p.symbol] += int(p.quantity)
    state = {"clean": bool(rec.clean), "blocking": sorted({d.kind.value for d in rec.blocking}),
             "ledger": dict(sorted(ledger.items())),
             # the contracts where the ledger holds more than the broker (a sale by hand, say)
             "ledger_above_broker": sorted({d.symbol for d in rec.blocking
                                            if d.kind.value in LEDGER_ABOVE_BROKER and d.symbol})}
    if service.store.get("paper_portfolio_reconciled") != state:
        service.store.put("paper_portfolio_reconciled", state, now)
        service.store.event(now, RECONCILED, **state)
    refresh_exposure_halt(service, now)


# ---------------------------------------------------------------------------- the exposure halt
def protection_gaps(service) -> tuple[list[str], list[str]]:
    """THE OWNER'S POINT 4 (DECIDED 89), each held idea as what it holds and what is missing, in two
    lists. STOPS: every held idea whose stop is not confirmed: not WORKING at the broker as the
    broker lists it now (an order the broker did not list is unknown to the core,
    ``PortfolioPaperBroker._order``) for what the idea holds less what is committed to its exits in
    flight (its exits the broker lists working), or an open ``PROTECTION_EXCEPTIONS`` of the core
    for the idea (an exit of unknown outcome among them); these hold the halt.
    TARGETS: every held idea with a target that is not so listed (the core may have recorded it as
    not replaced, ``TARGET_NOT_REPLACED``); these are alerted, never halted. READS the broker's open
    orders once (``BrokerError`` when they cannot be read: the caller treats that as unconfirmed)."""
    store = service.coordinator.store
    held = [p for p in store.positions() if p.quantity > 0]
    if not held:
        return [], []
    listed = {o.order_ref: o for o in service.broker.open_orders()}
    open_exc = store.exceptions(open_only=True)
    kept = service.store.get(STOP_KEPT_KEY) or {}  # stops kept for a stale quote, and why
    exits = {r.order_ref: r.idea_id for r in store.orders() if r.role.value == "EXIT"}
    stops, targets = [], []
    for p in held:
        # what the idea holds less its exits the broker LISTS working now (an exit in flight);
        # an exit of unknown outcome commits nothing here: it is an open exception above
        cover = p.quantity - sum(o.remaining for ref, o in listed.items()
                                 if exits.get(ref) == p.idea_id and _listed(listed, ref, 0))
        mine = [e for e in open_exc if e.idea_id == p.idea_id]
        kinds = sorted({e.kind for e in mine if e.kind in PROTECTION_EXCEPTIONS})
        # an idea held with no stop price is UNPROTECTED (the review's C4: never taken as protected)
        stop_ok = cover <= 0 or (p.stop_price is not None and _listed(listed, p.stop_ref, cover))
        if not stop_ok or kinds:
            stops.append(f"idea {p.idea_id} holds {p.quantity}: "
                         + ("no stop price: unprotected" if cover > 0 and p.stop_price is None
                            else "missing its stop" if not stop_ok else "its stop listed")
                         + (f" (open: {', '.join(kinds)})" if kinds else ""))
        if cover > 0 and p.target_price is not None and not _listed(listed, p.target_ref, cover):
            why = ("cancelled for an exit that ended without flattening the idea and not placed "
                   "again (apart from its stop, outside their one-cancels-other group, the two "
                   "could sell more than is held)"
                   if any(e.kind == TARGET_NOT_REPLACED for e in mine)
                   else "cancelled for a close that was then refused: the quote was stale "
                   f"immediately before the stop's cancel, so the stop was kept ({kept[p.stop_ref]})"
                   if p.stop_ref in kept
                   else "the broker does not list it working (cancelled for an exit that did "
                   "not complete, or not shown)")
            s = listed.get(p.stop_ref) if p.stop_ref else None
            stop = (f"its stop {p.stop_ref} at {s.stop_price} is listed working at the broker for "
                    f"{s.remaining}" if stop_ok and s is not None
                    else "its stop is NOT confirmed (see the halt)")
            targets.append(f"idea {p.idea_id} holds {p.quantity}; {stop}; its target at "
                           f"{p.target_price} is not working: {why}")
    return stops, targets


def _listed(listed: dict, ref: str | None, cover: int) -> bool:
    """The order ``ref`` WORKING as the broker listed it (not pending its cancel), a sale, for at
    least ``cover``."""
    o = listed.get(ref) if ref else None
    return (o is not None and o.working and o.status != OrderStatus.PENDING_CANCEL
            and o.side == OrderSide.SELL and o.remaining >= cover)


def exposure_problem(service) -> str | None:
    """Why no opening and no addition may be sent now in ANY idea of the session (``EXPOSURE_HALT``
    and what is held and missing: a stop), or None. Fails closed: protection that cannot be read is
    unconfirmed."""
    try:
        stops, _ = protection_gaps(service)
    except Exception as exc:  # noqa: BLE001 - any failed read: nothing is confirmed
        return f"{EXPOSURE_HALT}: the protection could not be read ({type(exc).__name__})"
    return f"{EXPOSURE_HALT}: {'; '.join(stops)}" if stops else None


def refresh_exposure_halt(service, now: datetime) -> str | None:
    """Bring the halt of new exposure up to now (each cycle, after the reconciliation): the binding
    refuses every opening and addition while it is set and checks again, fresh, before each one
    (``PortfolioPaperBroker.submit``); protective orders, amendments of protection and exits still
    pass. Journaled when it starts and when it lifts; alerted while it lasts, the text saying what
    is held and what is missing; it lifts by itself once the broker's listing confirms every held
    idea's stop (or the idea is flat). A held idea whose target is not working is alerted on its
    own (``TARGET_ALERT``: what is held, the stop, that the target is not working and why), without
    halting."""
    broker = service.broker
    broker.exposure_check = lambda: exposure_problem(service)
    take = getattr(broker, "take_stop_kept_reports", None)
    reports = take() if callable(take) else []
    if reports:  # DECIDED 94: each stop kept for a stale quote, journaled and remembered
        kept = dict(service.store.get(STOP_KEPT_KEY) or {})
        for r in reports:
            service.store.event(now, STOP_KEPT, **r)
            kept[r["stop_ref"]] = r["why"]
        service.store.put(STOP_KEPT_KEY, kept, now)
    problem = exposure_problem(service)
    broker.exposure_halt = problem
    before = service.store.get(EXPOSURE_KEY)
    if problem != before:
        service.store.put(EXPOSURE_KEY, problem, now)
        service.store.event(now, EXPOSURE_LIFTED if problem is None else EXPOSURE_HALTED,
                            detail=problem or (before or ""))
    keep = set()
    if problem is not None:
        keep.add(EXPOSURE_ALERT)
        service.alerter.raise_(EXPOSURE_ALERT, N.UNPROTECTED_POSITION,
                               "New exposure halted: protection not confirmed",
                               f"{problem}. No opening and no addition in any idea of the session "
                               "until the broker lists that protection again; exits, protective "
                               "orders and their amendments still pass. Check the session's "
                               "orders in TWS; protect or exit by hand if the bot cannot.", now)
    service.alerter.sweep(EXPOSURE_ALERT, keep, now)
    try:
        _, targets = protection_gaps(service)
    except Exception:  # noqa: BLE001 - unreadable: the halt above already says so
        targets = []
    keep = set()
    if targets:
        keep.add(TARGET_ALERT)
        service.alerter.raise_(TARGET_ALERT, N.EXECUTION_EXCEPTION,
                               "Target not working: the shares keep their stop only",
                               "; ".join(targets) + ". The idea stays protected by that stop; the "
                               "target level is not worked by the bot. If the close of this idea "
                               "was refused or not completed, the publisher's idea is closed in "
                               "the interpreter's book: the bot does not act on it again (a later "
                               "close, stop change or target change of it is held), and no "
                               "instruction can set a new target for it. Sell the shares by hand "
                               "in TWS when you want them sold, then stop the service (no "
                               "operator tool settles the ledger in paper mode); until then the "
                               "stop protects them.", now)
    service.alerter.sweep(TARGET_ALERT, keep, now)
    return problem


# ---------------------------------------------------------------------------- the count
def _ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _t(value: str) -> datetime:
    return datetime.fromisoformat(value)


def count_round_trips(state_dir: str | Path) -> dict:
    """READS ONLY the campaign's runtime state directory (its execution journal and its service
    events). A COMPLETED round trip is an idea that was opened (an entry fill), held, and flat again
    (its ledger at zero after its last fill), followed by a reconciliation that found the ledger and
    the broker agreeing (no blocking discrepancy). For each, which of the owner's four kinds it
    included: an OVERLAPPING idea (another idea held at the same time, any family), a REDUCTION (a
    partial exit filled), an AMENDMENT (a stop or target change applied at the broker), a RECONNECT
    (a service restart or a broker reconnect while it was held). Counts only: no level, no account,
    no post."""
    state = Path(state_dir)
    ex, rt = _ro(state / "execution.sqlite3"), _ro(state / "runtime.sqlite3")
    try:
        fills = ex.execute("SELECT f.idea_id, f.role, f.side, f.quantity, f.executed_at, "
                           "i.action FROM exec_fills f LEFT JOIN exec_orders o "
                           "ON o.order_ref = f.order_ref LEFT JOIN exec_intents i "
                           "ON i.order_ref = o.intent_ref ORDER BY f.executed_at").fetchall()
        intents = ex.execute("SELECT idea_id, action, state FROM exec_intents").fetchall()
        positions = {r["idea_id"]: r for r in ex.execute("SELECT * FROM exec_positions")}
        events = rt.execute("SELECT at, event, detail FROM service_events ORDER BY seq").fetchall()
    finally:
        ex.close()
        rt.close()
    life: dict[str, dict] = {}
    for f in fills:
        idea = life.setdefault(f["idea_id"], {"held": 0, "start": None, "end": None,
                                              "reduction": False, "exit": None})
        signed = f["quantity"] if f["role"] == "ENTRY" else -f["quantity"]
        if idea["start"] is None and f["role"] == "ENTRY":
            idea["start"] = _t(f["executed_at"])
        idea["held"] += signed
        if f["role"] == "EXIT" and f["action"] == "REDUCE":
            idea["reduction"] = True
        if idea["held"] <= 0 and idea["start"] is not None:
            idea["end"] = _t(f["executed_at"])
            idea["exit"] = {"EXIT": "publisher", "STOP": "stop", "TARGET": "target"}.get(
                f["role"], f["role"].lower())
    amended = {r["idea_id"] for r in intents if r["action"] == "MODIFY" and r["state"] == "APPLIED"}
    restarts = [_t(e["at"]) for e in events if (e["event"] == "SERVICE_START" and json.loads(
        e["detail"]).get("restart")) or e["event"] == "BROKER_RECONNECTED"]
    clean_at = [_t(e["at"]) for e in events if e["event"] == RECONCILED
                and json.loads(e["detail"]).get("clean")]
    last = next((json.loads(e["detail"]) for e in reversed(events) if e["event"] == RECONCILED),
                {})
    above = set(last.get("ledger_above_broker", ()))  # as the LAST reconciliation found it
    out_rows, per_family = [], defaultdict(lambda: {"completed": 0, **{k: 0 for k in KINDS}})
    for idea_id, idea in sorted(life.items(), key=lambda kv: kv[1]["start"] or datetime.max):
        start, end = idea["start"], idea["end"]
        if start is None:
            continue
        pos = positions.get(idea_id)
        family = pos["symbol"] if pos is not None else "?"
        if pos is not None and pos["mapping_terms"]:
            family = json.loads(pos["mapping_terms"]).get("family", family)
        flat = end is not None and pos is not None and pos["quantity"] == 0
        agreed = flat and any(t >= end for t in clean_at)
        stop = end or datetime.max.replace(tzinfo=start.tzinfo)
        kinds = {
            "overlapping": any(o_id != idea_id and o["start"] is not None and o["start"] < stop
                               and (o["end"] or datetime.max.replace(tzinfo=start.tzinfo)) > start
                               for o_id, o in life.items()),
            "reduction": idea["reduction"],
            "amendment": idea_id in amended,
            "reconnect": any(start <= t <= stop for t in restarts),
        }
        completed = bool(flat and agreed)
        # held in the ledger while the broker holds less of the contract: ended outside the bot
        # (a sale by hand, say). Never counted, and never shown as simply open.
        disagrees = not flat and pos is not None and pos["symbol"] in above
        out_rows.append({"family": family, "completed": completed,
                         "ended_by": idea["exit"] if flat else None, "disagrees": disagrees,
                         **{k: bool(v) for k, v in kinds.items()}})
        if completed:
            per_family[family]["completed"] += 1
            for k in KINDS:
                per_family[family][k] += int(kinds[k])
    done = sum(r["completed"] for r in out_rows)
    return {"target": TARGET_ROUND_TRIPS, "completed": done,
            "remaining": max(TARGET_ROUND_TRIPS - done, 0),
            "disagreeing": sum(r["disagrees"] for r in out_rows),
            "per_family": {f: dict(v) for f, v in sorted(per_family.items())},
            "ideas": out_rows}


def render_count(report: dict) -> str:
    """The count as text. A family's name stands on a line of its own and the counts on the next
    (the documents' rule: never a market's name beside two or more numbers in one sentence)."""
    lines = [(f"completed round trips: {report['completed']} of {report['target']} "
              f"({report['remaining']} to go)")]
    if report.get("disagreeing"):
        lines.append(f"  NOT COUNTED: {report['disagreeing']} idea(s) the ledger still holds while "
                     "the broker does not (ended outside the bot, a sale by hand?); nothing in "
                     "paper mode settles the ledger: the campaign cannot count them")
    for family, row in report["per_family"].items():
        lines.append(f"  family {family}.")
        lines.append("    " + "; ".join([f"completed: {row['completed']}",
                                         *(f"{k}: {row[k]}" for k in KINDS)]))
    for n, r in enumerate(report["ideas"], 1):
        kinds = ", ".join(k for k in KINDS if r[k]) or "none of the four"
        state = (f"completed, ended by {r['ended_by']}" if r["completed"]
                 else "flat, not yet reconciled" if r["ended_by"]
                 else "held by the ledger, not by the broker: not counted"
                 if r.get("disagrees") else "open")
        lines.append(f"  idea {n}.")
        lines.append(f"    family {r['family']}; {state}; {kinds}")
    return "\n".join(lines)


__all__ = ["EXPOSURE_HALT", "EXPOSURE_HALTED", "EXPOSURE_LIFTED", "KINDS", "PROTECTION_EXCEPTIONS",
           "RECONCILED", "SIZED", "SIZE_HELD", "SIZE_ZERO", "STOP_KEPT", "TARGET_ALERT",
           "TARGET_NOT_REPLACED",
           "TARGET_ROUND_TRIPS", "anchor_limits",
           "count_round_trips", "exposure_problem", "hand_close_limit", "idea_flat",
           "protection_gaps",
           "record_reconciliation",
           "refresh_exposure_halt", "render_count", "size_openings"]
