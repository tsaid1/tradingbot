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
* A SALE BY HAND (DECIDED 94, PF3; ``journal_allocations``, ``hand_sales``,
  ``settle_hand_sales``): the owner's attribution, applied by the execution core in the first
  cycle after the paper HALT, is recorded in the campaign journal; new exposure stays halted from
  the moment the session sees a sale by hand until it is attributed and the ledger, the journal's
  implied position, the broker's position and the remaining stops agree (journaled, alerted with
  what the owner types);
* the anchored entry's limits for the binding's send deadline (``anchor_limits``);
* the evidence the round-trip count reads (``record_reconciliation``) and the count itself
  (``count_round_trips``; ``scripts/paper_portfolio_count.py`` prints it: counts only, no level, no
  account).

It never names the order module: what it needs of the experiment (its rules, the balance, the
sizing rule) it reads from the binding the assembly built.
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from tradingbot.event_models import ParsedPost
from tradingbot.execution.broker import WORKING_STATUSES, OrderSide, OrderStatus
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
# the review's D2: an addition whose idea the ledger does not hold is never sized as an opening
ADD_NOT_HELD = "PORTFOLIO_ADD_IDEA_NOT_HELD"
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
# the review's round 5, section 4: a stop kept and since gone (not listed working, or its cancel
# confirmed in the core's journal) is no longer remembered as kept
STOP_KEPT_CLEARED = "PAPER_PORTFOLIO_STOP_KEPT_CLEARED"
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


def hand_close_limit(broker, coordinator, runtime_store=None) -> None:
    """At start (``runtime.paper.hand_limits``): the close's quote-age limit and its clock, for the
    binding's check immediately before a stop's cancel (DECIDED 94). The core's OWN policy object
    and clock, never a copy: the binding reads ``policy.max_quote_age_seconds`` when it checks, so
    the two checks always judge against the same value with the same clock."""
    broker.close_policy = coordinator.policy
    broker.close_clock = coordinator.clock
    broker.idea_flat = lambda ref: idea_flat(coordinator, broker, ref)
    broker.reduction_pending = lambda ref: reduction_pending(coordinator, ref)
    broker.protection_note = lambda: runaway_note(coordinator, broker)
    broker.idea_holdings = lambda ref: idea_holdings(coordinator, ref)


def idea_holdings(coordinator, order_ref: str) -> tuple[Decimal, Decimal] | None:
    """THE NARROW RETRY PER IDEA (the review's D5): what the idea of the order ``order_ref`` holds
    in the core's ledger (its order rows name the idea) and what every OTHER idea of its contract
    holds; None when the order's idea is not known."""
    idea = {r.order_ref: r.idea_id for r in coordinator.store.orders()}.get(order_ref)
    positions = coordinator.store.positions()
    mine = next((p for p in positions if p.idea_id == idea), None) if idea else None
    if mine is None:
        return None
    con = _con_id(mine)
    others = sum((Decimal(p.quantity) for p in positions
                  if p.idea_id != idea and _con_id(p) == con), Decimal(0))
    return Decimal(mine.quantity), others


def runaway_note(coordinator, broker) -> str:
    """THE OWNER'S C7, its delivery (the review's round 5): the sentence the runaway HALT carries in
    its own text, written when it engages: every held idea, its contract and its id, what it
    holds, its stop and that stop as this session last saw it (the binding's callbacks; no read).
    The marker survives a restart and the PAPER:HALT alert delivers its text every cycle, so the
    owner is told even when that cycle's refresh fails. Empty when nothing is held."""
    held = [p for p in coordinator.store.positions() if p.quantity > 0]
    if not held:
        return ""
    ideas = "; ".join(
        f"idea {p.idea_id} in {p.symbol} (contract id {_con_id(p)}) holds {p.quantity}, its stop "
        f"{p.stop_ref} at {p.stop_price}: {broker.last_seen(p.stop_ref)}" for p in held)
    return (f"THE HELD SHARES MAY LACK PROTECTION: {ideas}. Verify each position and its working "
            "stop in TWS. ")


def reduction_pending(coordinator, order_ref: str) -> bool:
    """Whether the idea of the protective order ``order_ref`` has a publisher's REDUCTION recorded
    and not yet sent (``IntentState.RECORDED``): the core then shrinks that idea's stop to make room
    for it (the lead's decision on the review's section 5: the quote's age is judged there, as
    before a stop's cancel). An order of no known idea: False."""
    from tradingbot.execution.store import IntentState
    from tradingbot.models import Action
    idea = next((p.idea_id for p in coordinator.store.positions()
                 if order_ref in (p.stop_ref, p.target_ref, p.backstop_ref)), None)
    if idea is None:
        return False
    return any(i.idea_id == idea and i.action == Action.REDUCE
               for i in coordinator.store.intents(frozenset({IntentState.RECORDED})))


RECONCILED_KEY = "paper_portfolio_reconciled"  # the last reconciliation's state (record_reconciliation)


def idea_flat(coordinator, broker, order_ref: str) -> bool:
    """Whether the protective order ``order_ref`` belongs to an idea the execution core's ledger
    holds nothing of (its stop, target or backstop): the core cancels such an order as
    housekeeping, never to make room for an exit (the independent review, section 5: no check of
    the exit applies to it). Only on a FRESH agreement made at the moment of the cancel (the
    review's round 5, section 2; the record of the last reconciliation describes the state before
    the fill that made the idea flat): the ledger's total in the idea's contract equals the
    broker's position the core read in this same set of reads (``positions_read``: read after the
    executions the ledger was brought up to date with), and the campaign journal's implied
    position agrees with both. Otherwise, or with no such read, False: the cancel is judged as
    before (a stop kept and alerted is the safer error). An order of no known idea: False."""
    positions = coordinator.store.positions()
    p = next((q for q in positions if order_ref in (q.stop_ref, q.target_ref, q.backstop_ref)),
             None)
    if p is None or p.quantity != 0:
        return False
    con = _con_id(p)
    seen = getattr(broker, "positions_read", None)
    if con is None or seen is None:
        return False
    try:
        agreement = broker.position_agreement(read=False)
    except Exception:  # noqa: BLE001 - not known: judged as before
        return False
    if agreement.get("con_id") != con or agreement.get("implied") is None:
        return False
    ledger = sum((Decimal(q.quantity) for q in positions if _con_id(q) == con), Decimal(0))
    return ledger == Decimal(seen.get(con, 0)) == Decimal(agreement["implied"])


# ---------------------------------------------------------------------------- a sale by hand (PF3)
ALLOCATION_JOURNALED = "PAPER_PORTFOLIO_ALLOCATION_JOURNALED"
ALLOCATION_NOT_JOURNALED = "PAPER_PORTFOLIO_ALLOCATION_NOT_JOURNALED"
ALLOCATION_KEY = "paper_portfolio_allocation_problems"
ALLOCATION_ALERT = "PORTFOLIO:ALLOCATION_NOT_JOURNALED"


def attributions_applied(service, results: list[dict]) -> None:
    """After the service applied the operator queue (``runtime.paper.operator_requests_applied``,
    every cycle that applies it, before the cycle reads a post): every allocation the execution
    core holds is recorded in the campaign journal (``journal_allocations``)."""
    journal_allocations(service)


# the review's round 4: what the alerts of a sale by hand say of its deadline
SAME_DAY = ("it must be applied before the broker's day ends: after it the attribution is "
            "refused and trading in that contract has ended for the campaign")


def attributions_waiting(service, pending: list[dict], listed: dict | None = None) -> list[str]:
    """``waiting_attributions``' texts, in the queue's order."""
    return list(waiting_attributions(service, pending, listed).values())


def waiting_attributions(service, pending: list[dict],
                         listed: dict | None = None) -> dict[int, str]:
    """THE REVIEW'S SECTION 6: an allocation must not make the guard agree while a stop of the bot
    still works for the shares sold. Before the queue is applied: for each pending attribution,
    the idea's stop and target as the broker lists them now must each sell no more than what the
    idea will keep (what its ledger holds less the shares attributed); else nothing in the queue
    is applied and the text says which order to reduce, or cancel, to how much. Left to the
    execution core (which applies or refuses it on its own rules): an idea the ledger does not
    know, an execution this session has not seen in its contract, an allocation already applied.
    The shares counted are at most what each execution has left to allot. {request id: what it
    waits for}. Reads the listing once (``listed``: a listing already read)."""
    from tradingbot.execution import operator_catalog as cat
    from tradingbot.runtime.operator_actions import ATTRIBUTE
    attributions = [r for r in pending if r["action"] == ATTRIBUTE]
    if not attributions:
        return {}
    if listed is None:
        listed = {o.order_ref: o for o in service.broker.open_orders()}
    known = {e["exec_id"]: int(Decimal(e["shares"])) for e in service.broker.hand_executions()
             if e["side"] == "SELL"}
    store, out = service.coordinator.store, {}
    rows = {r.order_ref: r for r in store.orders()}
    for req in attributions:
        pos = store.position(req["target"])
        try:
            execs = cat.parse_executions(req["outcome"] or "")
        except ValueError:
            continue  # malformed: the core refuses it
        if pos is None or any(e not in known or store.allocation(e, req["target"]) is not None
                              for e in execs):
            continue
        shares = sum(min(q, known[e] - int(store.attributed_quantity(e)))
                     for e, q in execs.items())
        if shares <= 0:
            continue
        keep = max(int(pos.quantity) - shares, 0)
        over = [(what, ref, n) for what, ref in (("stop", pos.stop_ref),
                                                 ("target", pos.target_ref))
                if (n := _oversell_left(listed, ref, rows)) > keep]
        if over:
            todo = " and ".join(f"its {what} {ref} from {n} to {keep}" if keep else
                                f"cancel its {what} {ref} (it sells {n})" for what, ref, n in over)
            out[req["id"]] = (
                f"the attribution of {shares} to idea {req['target']} (request {req['id']}) "
                + (f"waits: the bot's orders still sell more than the idea will keep ({keep}); "
                   f"in TWS reduce {todo}" if keep else
                   f"waits: the idea will keep nothing; in TWS {todo}")
                + f"; {SAME_DAY}")
    return out


def journal_allocations(service) -> list[dict]:
    """The campaign journal's record of each allocation of a sale by hand, written AFTER the
    execution core's own (its ``exec_attributions`` row), once per (execution, idea): the position
    the journal implies then counts it, so the guard's position check agrees with the broker and
    orders are possible again. Run after the queue is applied and again in every cycle's refresh
    (idempotent). One the core wrote before this service started (a crash between the two writes)
    is a REPAIR, ``repaired``, built from the core's own row, so it is made also after the broker's
    day has ended. A record that cannot be written is journaled and alerted; the guard keeps
    refusing every order while the two positions differ."""
    now = service.clock()
    written, problems = [], []
    for row in service.coordinator.store.attributions():
        pair = {"exec_id": row["broker_exec_id"], "idea_id": row["idea_id"]}
        try:
            status = service.broker.record_allocation(
                **pair, shares=int(row["quantity"]), request_id=row["request_id"])
        except Exception as exc:  # noqa: BLE001 - journaled and alerted; the guard holds
            problems.append(f"{pair['exec_id']} to idea {pair['idea_id']}: "
                            f"{type(exc).__name__}: {exc}")
            continue
        if status == "RECORDED":
            rec = {**pair, "shares": int(row["quantity"]), "request_id": row["request_id"],
                   "core_at": row["at"],
                   "repaired": datetime.fromisoformat(row["at"]) < service.started_at}
            service.store.event(now, ALLOCATION_JOURNALED, **rec)
            written.append(rec)
    if (service.store.get(ALLOCATION_KEY) or []) != problems:
        service.store.put(ALLOCATION_KEY, problems, now)
        if problems:
            service.store.event(now, ALLOCATION_NOT_JOURNALED, problems=problems)
    keep = set()
    if problems:
        keep.add(ALLOCATION_ALERT)
        service.alerter.raise_(ALLOCATION_ALERT, N.EXECUTION_EXCEPTION,
                               "Sale by hand attributed but not in the campaign journal",
                               "; ".join(problems) + ". The ledger has it; the campaign journal "
                               "does not, so the guard refuses every order of the session while "
                               "the broker's position differs from what the journal implies.",
                               now)
    service.alerter.sweep(ALLOCATION_ALERT, keep, now)
    return written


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
    ideas_of: dict[str, tuple] = {}  # an addition's idea as found (held, average, stop): D1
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
        idea_facts = None
        if a.action == Action.ADD:
            pos = service.coordinator.store.position(a.idea_reference or "")
            if pos is None or pos.quantity <= 0:  # the review's D2: held outright, never sized
                held_codes[a.action_id] = ADD_NOT_HELD  # as a fresh opening
                continue
            idea_held, idea_avg, stop = pos.quantity, _dec(pos.avg_price), _dec(pos.stop_price)
            idea_facts = (Decimal(idea_held), idea_avg, stop)  # for the guard's own bounds (D1)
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
        if idea_facts is not None:
            ideas_of[a.action_id] = idea_facts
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
            broker.record_size(ref, units, evidence, idea=ideas_of.get(action_id))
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
    if service.store.get(RECONCILED_KEY) != state:
        service.store.put(RECONCILED_KEY, state, now)
        service.store.event(now, RECONCILED, **state)
    refresh_exposure_halt(service, now)


# ---------------------------------------------------------------------------- the exposure halt
def protection_gaps(service, listed: dict | None = None) -> tuple[list[str], list[str]]:
    """THE OWNER'S POINT 4 (DECIDED 89): the stops' and the targets' texts of ``_protection``."""
    stops, targets = _protection(service, listed)
    return [text for _, text in stops], targets


def _protection(service, listed: dict | None = None) -> tuple[list[tuple], list[str]]:
    """THE OWNER'S POINT 4 (DECIDED 89), each held idea as what it holds and what is missing, in two
    lists (the stops' as (the idea's ledger row, the text): the owner's C7 names the idea). STOPS: every held idea whose stop is not confirmed: not WORKING at the broker as the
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
    if listed is None:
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
            stops.append((p, f"idea {p.idea_id} holds {p.quantity}: "
                          + ("no stop price: unprotected" if cover > 0 and p.stop_price is None
                             else "missing its stop" if not stop_ok else "its stop listed")
                          + (f" (open: {', '.join(kinds)})" if kinds else "")))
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


def _gone_stops(service, refs) -> list[str]:
    """Of the stops remembered as kept, those since gone: their cancel confirmed in the core's
    journal, or not listed working by the broker now (a listing that cannot be read clears only
    on the journal)."""
    core = service.coordinator.store
    try:
        listed = {o.order_ref: o for o in service.broker.open_orders()}
    except Exception:  # noqa: BLE001 - unreadable: the journal alone decides
        listed = None
    return [ref for ref in refs
            if any(e.event in ("CANCEL_CONFIRMED", "PROTECTIVE_CANCELLED")
                   for e in core.journal(ref))
            or (listed is not None and not _listed(listed, ref, 0))]


def _listed(listed: dict, ref: str | None, cover: int) -> bool:
    """The order ``ref`` WORKING as the broker listed it (not pending its cancel), a sale, for at
    least ``cover``."""
    o = listed.get(ref) if ref else None
    return (o is not None and o.working and o.status != OrderStatus.PENDING_CANCEL
            and o.side == OrderSide.SELL and o.remaining >= cover)


def exposure_problem(service, *, read: bool = False) -> str | None:
    """Why no opening and no addition may be sent now in ANY idea of the session, or None: a held
    idea's stop not confirmed (``EXPOSURE_HALT`` and what is held and missing); a sale by hand not
    settled (``HAND_HALT``, ``hand_sales``). Fails closed: protection that cannot be read is
    unconfirmed. ``read``: the broker's position read now (each cycle); without it (the binding's
    check before every BUY) the position the campaign journal implies stands for it (the guard
    refuses every order while the two differ)."""
    try:
        listed = {o.order_ref: o for o in service.broker.open_orders()}
        stops, _ = protection_gaps(service, listed)
        hand = hand_sales(service, listed, read=read)
    except Exception as exc:  # noqa: BLE001 - any failed read: nothing is confirmed
        return f"{EXPOSURE_HALT}: the protection could not be read ({type(exc).__name__})"
    parts = [f"{EXPOSURE_HALT}: {'; '.join(stops)}"] if stops else []
    if hand["problem"]:
        parts.append(f"{HAND_HALT}: {hand['problem']}")
    over = excess_sells(service, listed, hand)
    if over["excess"] > 0:
        parts.append(f"{SELLS_HALT}: {over['problem']}")
    return "; ".join(parts) or None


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
    kept = dict(service.store.get(STOP_KEPT_KEY) or {})
    if reports:  # DECIDED 94: each stop kept for a stale quote, journaled and remembered
        for r in reports:
            service.store.event(now, STOP_KEPT, **r)
            kept[r["stop_ref"]] = r["why"]
    gone = _gone_stops(service, kept) if kept else []
    for ref in gone:  # the review's round 5: never "the stop was kept" for a stop that is gone
        kept.pop(ref)
        service.store.event(now, STOP_KEPT_CLEARED, stop_ref=ref)
    if reports or gone:
        service.store.put(STOP_KEPT_KEY, kept, now)
    alert_protection_refused(service, now)
    # the first session's evidence is NOT journaled here (the review's round 7): the paper cycle's
    # end and start journal it (``journal_evidence``), so that nothing it does can keep the checks
    # below from running
    # the review's round 4: the campaign journal's record of every attribution the core holds,
    # idempotent, EVERY cycle (a waiting request no longer blocks the repair of a crash between
    # the core's write and the journal's)
    journal_allocations(service)
    with contextlib.suppress(Exception):  # unreadable: the halt below fails closed and says so
        settle_hand_sales(service, now)
    with contextlib.suppress(Exception):
        alert_excess_sells(service, now)
    problem = exposure_problem(service, read=True)
    broker.exposure_halt = problem
    before = service.store.get(EXPOSURE_KEY)
    if problem != before:
        service.store.put(EXPOSURE_KEY, problem, now)
        service.store.event(now, EXPOSURE_LIFTED if problem is None else EXPOSURE_HALTED,
                            detail=problem or (before or ""))
    keep = set()
    if problem is not None:
        keep.add(EXPOSURE_ALERT)
        passes = ("exits, protective orders and their amendments still pass"
                  if broker.halted() is None else
                  # the review's round 5: while the session is HALTED nothing passes at all
                  "the session is also HALTED, so nothing is sent at all, not even an exit, a "
                  "protective order or an amendment, until you remove the HALT marker with the "
                  "service stopped")
        service.alerter.raise_(EXPOSURE_ALERT, N.UNPROTECTED_POSITION,
                               "New exposure halted: protection not confirmed",
                               f"{problem}. No opening and no addition in any idea of the session "
                               f"until the broker lists that protection again; {passes}. Check the "
                               "session's orders in TWS; protect or exit by hand if the bot "
                               "cannot.", now)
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
                               "in TWS when you want them sold, by the runbook (docs/RUNTIME.md, "
                               "paper portfolio mode, a sale by hand: the HALT first, the stop "
                               "reduced or cancelled, the sale, its attribution the same day); "
                               "until then the stop protects them.", now)
    service.alerter.sweep(TARGET_ALERT, keep, now)
    return problem


# ------------------------------------------------------- the first session's evidence (C10, item 10)
EVIDENCE = {"CLOSE_READ": "PAPER_PORTFOLIO_EVIDENCE_CLOSE_READ",
            "STOP_CANCEL_READ": "PAPER_PORTFOLIO_EVIDENCE_STOP_CANCEL_READ",
            "STOP_SHRINK_READ": "PAPER_PORTFOLIO_EVIDENCE_STOP_SHRINK_READ",
            "OPENING_SLACK": "PAPER_PORTFOLIO_EVIDENCE_OPENING_SLACK"}
EVIDENCE_PROBLEM = "PAPER_PORTFOLIO_EVIDENCE_PROBLEM"


def journal_evidence(service, now: datetime) -> None:
    """THE FIRST SESSION'S EVIDENCE (the review's C10; item 10): every passing check the binding
    kept in memory since the last call, journaled now, at the paper cycle's end and start
    (``runtime.paper.journal_evidence``; after the decisions, so it never delays one; never in the
    refresh: the review's round 7), one event per kind (``EVIDENCE``), each naming its idea and its
    contract. No alert. First the exceptions counted since the last call (``evidence_problems``:
    the hook's, and this journaling's own, noted by its caller), then the records, each taken once: a record whose journaling raises is PUT BACK
    on the binding, ahead of any kept since, the others are journaled all the same, and the first
    exception goes to the caller after them, so that the next call journals what was put back,
    once (the review's round 7: one raise no longer loses the rest, and a record that can never be
    journaled holds back no other)."""
    broker = service.broker
    problems = dict(getattr(broker, "evidence_problems", None) or {})
    if problems:  # the exceptions noted since the last call (the review's rounds 6 and 7)
        service.store.event(now, EVIDENCE_PROBLEM, counts=problems)
        broker.evidence_problems = {}
    take = getattr(broker, "take_evidence_reports", None)
    records = take() if callable(take) else []
    failed, first = [], None
    for r in records:
        try:
            fields = {k: v for k, v in r.items() if k not in ("kind", "action_idea_reference")}
            # a close's read: the ledger's idea of the action the core was executing (the review's
            # rounds 6 and 7), else the order rows
            idea = (_action_idea(service, r.get("action_idea_reference"))
                    or _evidence_idea(service, r))
            service.store.event(now, EVIDENCE[r["kind"]], idea_id=idea, **fields)
        except Exception as exc:  # noqa: BLE001 - not journaled: put back below, then raised
            failed.append(r)
            first = first or exc
    if failed:
        broker.put_back_evidence_reports(failed)  # the next call journals them
        raise first


def _action_idea(service, reference: str | None) -> str | None:
    """The LEDGER's idea of the non-opening the core executed (the review's round 7, shown on the
    real path). The real action (``event_models.TradeAction``) carries no ``idea_id``: it names the
    idea under ``idea_reference``, the key by which the core found the position it closed
    (``ExecutionCoordinator._open_position``) and whose ``idea_id`` the core's intent for that
    execution records. Read back from the core's ledger; None when the ledger does not hold it."""
    if not reference:
        return None
    pos = service.coordinator.store.position(reference)
    return pos.idea_id if pos is not None else None


def _evidence_idea(service, record: dict) -> str | None:
    """The idea of an evidence record from the core's ORDER ROWS, which keep every reference's
    idea (the review's round 6: a stop replaced under a new reference before the refresh still
    resolves; current positions no longer serve), else the core's intent of that reference (an
    exit); None when neither knows it."""
    core = service.coordinator.store
    rows = {r.order_ref: r.idea_id for r in core.orders()}
    for ref in (record.get("order_refs") or [record.get("order_ref")]):
        if not ref:
            continue
        if ref in rows:
            return rows[ref]
        intent = core.intent(ref)
        if intent is not None:
            return intent.idea_id
    return None


# ------------------------------------------------------- a protective order the runaway stop refused
RUNAWAY_PROTECTION_KEY = "paper_portfolio_runaway_protection"
RUNAWAY_PROTECTION = "PAPER_PORTFOLIO_RUNAWAY_REFUSED_PROTECTION"
RUNAWAY_PROTECTION_ALERT = "PORTFOLIO:RUNAWAY_PROTECTION"  # outside "PAPER:" (its own sweep)


def _last_listed(listed: dict | None, entry: str) -> str:
    """What the broker last listed of the idea opened by ``entry``: its sales working, or why not."""
    if listed is None:
        return "the broker's listing could not be read"
    mine = [o for ref, o in listed.items() if ref.startswith(f"{entry}.")
            and o.side == OrderSide.SELL]
    return ("; ".join(f"{o.order_ref} {o.order_type.value} for {o.remaining} "
                      f"({o.status.value})" for o in mine)
            or "no sale of it working")


def _con_id(p) -> int | None:
    try:
        return json.loads(p.contract).get("con_id") if p.contract else None
    except (TypeError, ValueError):
        return None


def _c7_line(k: dict) -> str:
    head = (f"idea {k['idea_id'] or '(unknown)'} in {k['symbol']} (contract id {k['con_id']}), "
            f"holding {k['holds']}: ")
    if k["kind"] == "GAP":  # state-based: no stop listed working for what it holds
        what = (f"no stop is listed working for what it holds ({k['gap']}; its stop "
                f"{k['order_ref']} at {k['stop_price']}): the HALT refuses any stop placed again")
    else:
        what = (f"its stop {k['order_ref']} for {k['quantity']} at {k['stop_price']} was NOT sent "
                f"({'an amendment' if k['kind'] == 'MODIFY' else 'a placement'})")
    return f"{head}{what}; the broker last listed for it: {k['last_listed']}"


def alert_protection_refused(service, now: datetime) -> None:
    """THE OWNER'S C7 (3 December). The runaway stop stays absolute; an alert of its own, in the
    same cycle (each cycle's refresh runs after the cycle's orders; a read still answers while
    halted), when the held shares may lack protection: the idea and the contract by name; what is
    held; what the broker last listed for that idea; verify the position and the working stops in
    TWS. Two triggers:
    - a PROTECTIVE frame the runaway stop refused (a SELL stop: the floor's stop placed again, a
      bracket's stop, a stop's amendment; an exit or a target is not protection);
    - STATE-BASED (the review's round 5): in the cycle the runaway stop engaged the HALT, every
      held idea whose stop is not listed working for what it holds (``_protection``'s rule): a
      close's sale refused after its netting cancelled the stop and the target leaves the shares
      without a stop, and the floor's stop is then refused by the HALT itself. Fails closed: a
      listing that cannot be read names every held idea.
    It stays open while the session is halted (no refresh runs then) and is resolved, journaled,
    at the first refresh after the HALT is removed."""
    take = getattr(service.broker, "take_protection_refused_reports", None)
    reports = take() if callable(take) else []
    take = getattr(service.broker, "take_runaway_engaged", None)
    engaged = take() if callable(take) else None
    known = list(service.store.get(RUNAWAY_PROTECTION_KEY) or [])
    if reports or engaged:
        try:
            listed = {o.order_ref: o for o in service.broker.open_orders()}
        except Exception:  # noqa: BLE001 - unreadable: said so in the alert
            listed = None
        positions = service.coordinator.store.positions()
        found = []
        for r in reports:
            entry = r["order_ref"].split(".STP")[0]
            pos = next((p for p in positions if (p.stop_ref or "").startswith(f"{entry}.")
                        or (p.target_ref or "").startswith(f"{entry}.")), None)
            found.append({**r, "idea_id": pos.idea_id if pos is not None else None,
                          "holds": int(pos.quantity) if pos is not None else None,
                          "last_listed": _last_listed(listed, entry)})
        if engaged:
            if listed is None:
                gaps = [(p, f"idea {p.idea_id} holds {p.quantity}: its stop cannot be confirmed")
                        for p in positions if p.quantity > 0]
            else:
                gaps, _ = _protection(service, listed)
            named = {f["idea_id"] for f in found}
            for p, text in gaps:
                if p.idea_id in named:  # its refused stop is already named
                    continue
                entry = (p.stop_ref or p.target_ref or "").split(".STP")[0].split(".TGT")[0]
                found.append({"kind": "GAP", "order_ref": p.stop_ref, "symbol": p.symbol,
                              "con_id": _con_id(p), "quantity": None,
                              "stop_price": p.stop_price, "gap": text,
                              "why": engaged["why"], "noted_at": engaged["noted_at"],
                              "idea_id": p.idea_id, "holds": int(p.quantity),
                              "last_listed": _last_listed(listed, entry)})
        for rec in found:
            service.store.event(now, RUNAWAY_PROTECTION, **rec)
            known.append(rec)
        if found:
            service.store.put(RUNAWAY_PROTECTION_KEY, known, now)
    keep = set()
    if known and service.broker.halted() is not None:
        keep.add(RUNAWAY_PROTECTION_ALERT)
        lines = "; ".join(_c7_line(k) for k in known)
        service.alerter.raise_(RUNAWAY_PROTECTION_ALERT, N.UNPROTECTED_POSITION,
                               "RUNAWAY HALT: the held shares may lack protection",
                               f"{lines}. Verify the position and the working stops in TWS now; "
                               "the session stays halted (the runaway stop is absolute).", now)
    elif known:
        service.store.put(RUNAWAY_PROTECTION_KEY, [], now)
        service.store.event(now, RUNAWAY_PROTECTION, resolved=len(known))
    service.alerter.sweep(RUNAWAY_PROTECTION_ALERT, keep, now)


# ------------------------------------------------------------------ the halt for a sale by hand
ATTRIBUTED_PREFIX = "ATTRIBUTED:"  # the execution core's fill id for an attribution
HAND_KEY = "paper_portfolio_sales_by_hand"
HAND_SEEN = "PAPER_PORTFOLIO_SALE_BY_HAND_SEEN"
HAND_SETTLED = "PAPER_PORTFOLIO_SALE_BY_HAND_SETTLED"
HAND_HALT = "PORTFOLIO_SALE_BY_HAND_NOT_SETTLED"
HAND_ALERT = "PORTFOLIO:SALE_BY_HAND"
HAND_NOTE = "sold by hand in TWS under the paper HALT"


def attribute_command(idea_id: str, executions: dict[str, int]) -> str:
    """The exact operator command that queues the attribution (``tb_operator.py attribute``)."""
    from tradingbot.execution import operator_catalog as cat
    return (f"PYTHONPATH=src python scripts/tb_operator.py --config <paper runtime config> "
            f"attribute {idea_id} {cat.executions_text(executions)} --note \"{HAND_NOTE}\" "
            f"--confirm \"{cat.attribute_phrase(idea_id, executions)}\"")


def _queue(service) -> list[dict]:
    """The operator queue's requests (read only; none when there is no queue or it is unreadable:
    the halt does not depend on it, only the alert's words do)."""
    from tradingbot.runtime.operator_actions import ATTRIBUTE, OperatorQueue
    path = Path(service.config.operator_db)
    if not path.exists():
        return []
    try:
        return [r for r in OperatorQueue(path).requests() if r["action"] == ATTRIBUTE]
    except Exception:  # noqa: BLE001 - the words only
        return []


def hand_sales(service, listed: dict, *, read: bool) -> dict:
    """THE HALT FOR A SALE BY HAND (DECIDED 94). From the moment the session sees an execution in
    its contract that is not the experiment's own (``hand_executions``: today's and every one
    received live; one journaled earlier stays known, ``HAND_KEY``) until it is SETTLED: allotted
    in full to the experiment's ideas by the owner's attribution (the execution core's), AND the
    four agree: the ledger in the contract, the position the campaign journal implies, the broker's
    position and the remaining stops (each held idea's stop listed working for what it holds less
    its exits in flight). While an attribution is queued and not applied, refused, or not queued,
    the halt holds and ``problem`` says why and what the owner types. A purchase by hand is not
    covered (no idea can be allotted it): it holds the halt. Returns the state (``problem`` None
    when nothing is unsettled); reads the operator queue for the words only."""
    broker, core = service.broker, service.coordinator.store
    pos = broker.position_agreement(read=read)
    implied = pos["implied"]
    at_broker = pos["broker"] if read else implied
    known = service.store.get(HAND_KEY) or {}
    seen = {e["exec_id"]: e for e in broker.hand_executions()}
    execs = {k: {**v, "reported": k in seen} for k, v in known.items()}
    for k, e in seen.items():
        execs.setdefault(k, {"side": e["side"], "shares": str(e["shares"]), "time": e["time"],
                             "settled_at": None, "reported": True})
    held = [p for p in core.positions() if p.quantity > 0 and p.symbol == pos["symbol"]]
    ledger = sum(int(p.quantity) for p in held)
    exits = {r.order_ref: r.idea_id for r in core.orders() if r.role.value == "EXIT"}
    stops = {}
    for p in held:
        cover = int(p.quantity) - sum(int(o.remaining) for ref, o in listed.items()
                                      if exits.get(ref) == p.idea_id and _listed(listed, ref, 0))
        s = listed.get(p.stop_ref) if p.stop_ref else None
        stops[p.idea_id] = {"holds": int(p.quantity), "cover": cover,
                            "stop": int(s.remaining) if s is not None and _listed(
                                listed, p.stop_ref, 0) else 0}
    state = {"symbol": pos["symbol"], "ledger": ledger,
             "implied": None if implied is None else int(implied),
             "broker": None if at_broker is None else int(at_broker), "stops": stops,
             "executions": execs, "unsettled": [], "problem": None}
    open_ = {k: v for k, v in execs.items() if v.get("settled_at") is None}
    if not open_:
        return state
    queue = _queue(service)
    words = []
    for ex_id, e in sorted(open_.items()):
        shares = int(Decimal(e["shares"]))
        if e["side"] != "SELL":
            words.append(f"a PURCHASE by hand of {shares} (execution {ex_id}): not covered (no "
                         "idea can be allotted a purchase); the session cannot continue with this "
                         "campaign's state (docs/RUNTIME.md, paper portfolio mode, a sale by hand)")
            state["unsettled"].append(ex_id)
            continue
        left = shares - int(core.attributed_quantity(ex_id))
        if left <= 0:
            continue
        state["unsettled"].append(ex_id)
        mine = [r for r in queue if ex_id in (r.get("outcome") or "")]
        last = mine[-1] if mine else None
        if not e["reported"]:
            how = ("the broker no longer reports it (an execution is reported on its own day "
                   "only): it can no longer be attributed (EXECUTION_NOT_AT_BROKER). The ledger "
                   "keeps those shares, the count counts no idea held in the contract, and the "
                   "guard refuses every order of the session. Nothing in the product settles it: "
                   "the way out is a new campaign: flatten the contract by hand in TWS (cancel "
                   "the session's orders, sell what is held), then on a later day start with a "
                   "fresh state directory and a fresh campaign journal (docs/RUNTIME.md, paper "
                   "portfolio mode, a sale by hand)")
        elif last is not None and last["status"] is None:
            waits = waiting_attributions(service, [last], listed).get(last["id"])
            how = (waits if waits else
                   f"its attribution is queued (request {last['id']}): the next cycle the service "
                   f"runs applies it; {SAME_DAY}")
        else:
            cmds = "; ".join(f"for idea {p.idea_id} (its stop {p.stop_ref}, its target "
                             f"{p.target_ref or 'none'}): "
                             f"{attribute_command(p.idea_id, {ex_id: n})}"
                             for p in held if (n := min(left, int(p.quantity))) > 0)
            refused = (f"its attribution (request {last['id']}) was REFUSED: "
                       f"{', '.join(last['reasons'])}; " if last is not None
                       and last["status"] == "REFUSED" else "")
            how = (f"{refused}set the HALT (if it is not set); reduce or cancel the stop and the "
                   "target of the idea you sold by the shares sold; attribute it TODAY (the broker "
                   f"reports an execution on its own day only: {SAME_DAY}) with: {cmds}")
        words.append(f"a sale by hand of {shares} (execution {ex_id}), {left} not attributed: "
                     f"{how}")
    agree = (ledger == state["broker"] == state["implied"]
             and all(v["stop"] == max(v["cover"], 0) for v in stops.values()))
    if not words and not agree:
        words.append(
            f"the sale by hand is attributed; waiting for the ledger ({ledger}), the campaign "
            f"journal ({state['implied']}), the broker's position ({state['broker']}) and the "
            "remaining stops (" + ", ".join(f"idea {i}: stop {v['stop']} for {v['cover']}"
                                            for i, v in stops.items()) + ") to agree")
    state["agree"] = agree
    state["problem"] = "; ".join(words) or None
    return state


def settle_hand_sales(service, now: datetime) -> dict:
    """Each cycle (``refresh_exposure_halt``, the broker's position read now): every new sale by
    hand journaled when first seen (``HAND_SEEN``) and remembered; once none is unsettled and the
    four agree, each open one is marked settled and ``HAND_SETTLED`` journals what lifted the halt
    (the four, side by side)."""
    listed = {o.order_ref: o for o in service.broker.open_orders()}
    state = hand_sales(service, listed, read=True)
    known = dict(service.store.get(HAND_KEY) or {})
    changed = False
    for k, e in state["executions"].items():
        if k not in known:
            known[k] = {key: e[key] for key in ("side", "shares", "time", "settled_at")}
            service.store.event(now, HAND_SEEN, exec_id=k, side=e["side"], shares=e["shares"],
                                time=e["time"])
            changed = True
    open_ = sorted(k for k, e in known.items() if e.get("settled_at") is None)
    if open_ and state["problem"] is None:
        for k in open_:
            known[k] = {**known[k], "settled_at": now.isoformat()}
        service.store.event(now, HAND_SETTLED, executions=open_, ledger=state["ledger"],
                            journal_implied=state["implied"], broker=state["broker"],
                            stops={i: v["stop"] for i, v in state["stops"].items()})
        changed = True
    if changed:
        service.store.put(HAND_KEY, known, now)
    keep = set()
    if state["problem"] is not None:
        keep.add(HAND_ALERT)
        service.alerter.raise_(HAND_ALERT, N.EXECUTION_EXCEPTION,
                               "Sale by hand not settled: no new exposure",
                               f"{state['problem']}. No opening and no addition in any idea of "
                               "the session until it is attributed and the ledger, the campaign "
                               "journal, the broker's position and the remaining stops agree.",
                               now)
    service.alerter.sweep(HAND_ALERT, keep, now)
    return state


# ------------------------------------------------------------------ sales above the position
SELLS_HALT = "PORTFOLIO_SELLS_EXCEED_POSITION"
SELLS_ALERT = "PORTFOLIO:SELLS_EXCEED_POSITION"
SELLS_SEEN = "PAPER_PORTFOLIO_SELLS_EXCEED_POSITION"
SELLS_KEY = "paper_portfolio_sells_exceed"


def _sell_left(listed: dict, ref: str | None) -> int:
    """What the order ``ref`` may still sell as the broker lists it (0: not a working sale); a
    child of an entry still working sells at most what that entry has filled."""
    o = listed.get(ref) if ref else None
    if o is None or not o.working or o.side != OrderSide.SELL:
        return 0
    parent = listed.get(o.parent_ref) if o.parent_ref else None
    if parent is not None and parent.working:
        return min(int(o.remaining), int(parent.filled_quantity))
    return int(o.remaining)


# the core's states of an order that may still sell (working, or not known to have ended)
_MAY_SELL = frozenset({*(s.value for s in WORKING_STATUSES), OrderStatus.UNKNOWN.value})


def _oversell_left(listed: dict, ref: str | None, rows: dict) -> int:
    """For the OVERSELL checks only (the review's round 4, B-1; never to confirm protection): what
    the own order ``ref`` may still sell. As the broker lists it when it lists it working; when the
    broker's read omits it (the binding then reports it UNKNOWN) or does not show it at all, and the
    core holds it as working or of unknown state, at its last known remaining (the binding's own
    state, else the core's row). A lagging read costs a cycle of waiting, never a zero."""
    n = _sell_left(listed, ref)
    if n or not ref:
        return n
    o = listed.get(ref)
    if o is not None and o.side == OrderSide.SELL and o.status == OrderStatus.UNKNOWN:
        return int(o.remaining)
    row = rows.get(ref)
    if o is None and row is not None and row.side == "SELL" and row.status in _MAY_SELL:
        return max(int(row.quantity) - int(row.filled_quantity), 0)
    return 0


def _resized(core, ref: str | None) -> str:
    """The core's last resize of the protective order ``ref`` (done or refused), in words."""
    if not ref:
        return ""
    for e in reversed(core.journal(ref)):
        if e.event == "PROTECTIVE_RESIZED":
            return (f" (resized by the bot from {e.detail.get('before')} to "
                    f"{e.detail.get('after')} at {e.at.isoformat(timespec='seconds')}: it sizes "
                    "protection to its ledger, which holds the shares sold by hand until they are "
                    "attributed)")
        if e.event == "PROTECTIVE_RESIZED_FAILED":
            return f" (the bot's resize of it was refused at {e.at.isoformat(timespec='seconds')})"
    return ""


def excess_sells(service, listed: dict, hand: dict) -> dict:
    """THE WRONG ORDER (DECIDED 94, the lead's item 4): the experiment's working sales in the
    session's contract (an entry's stop and target counted once: one cancels the other; its exits
    in flight added) against the broker's position (``hand``: ``hand_sales``' state; the journal's
    implied position when the broker was not read). Above it, if they all executed the account
    would be short: ``excess`` and ``problem`` name the orders and what to do in TWS (reduce or
    cancel which order by how much). Reads nothing itself."""
    core = service.coordinator.store
    at_broker = hand["broker"]
    exits: dict[str, list[str]] = defaultdict(list)
    rows = {r.order_ref: r for r in core.orders()}
    for r in rows.values():
        if r.role.value == "EXIT":
            exits[r.idea_id].append(r.order_ref)
    ideas, refs = [], set()
    # the review's C3: a stop and target count once only as a CONFIRMED pair (the broker's listing
    # echoed their common group with the pinned type, as the guard nets them); else each in full
    groups = service.broker.confirmed_groups()
    for p in core.positions():
        if p.symbol != hand["symbol"]:
            continue
        s, t = _oversell_left(listed, p.stop_ref, rows), _oversell_left(listed, p.target_ref, rows)
        x = sum(_oversell_left(listed, ref, rows) for ref in exits.get(p.idea_id, ()))
        refs |= {p.stop_ref, p.target_ref, *exits.get(p.idea_id, ())}
        pair = bool(groups.get(p.stop_ref)) and groups.get(p.stop_ref) == groups.get(
            p.target_ref)
        if s or t or x:
            ideas.append({"idea": p.idea_id, "holds": int(p.quantity), "stop_ref": p.stop_ref,
                          "stop": s, "target_ref": p.target_ref, "target": t, "exits": x,
                          "pair": pair, "sells": (max(s, t) if pair else s + t) + x})
    others = {ref: n for ref in listed if ref not in refs and (n := _sell_left(listed, ref))}
    total = sum(i["sells"] for i in ideas) + sum(others.values())
    excess = 0 if at_broker is None else max(total - at_broker, 0)
    out = {"total": total, "broker": at_broker, "excess": excess, "ideas": ideas,
           "others": others, "problem": None}
    if not excess:
        return out
    named = "; ".join(
        f"idea {i['idea']} (its ledger holds {i['holds']}): stop {i['stop_ref']} for {i['stop']}"
        f"{_resized(core, i['stop_ref'])}, target {i['target_ref']} for {i['target']}"
        f"{_resized(core, i['target_ref'])}"
        + ("" if i["pair"] or not (i["stop"] and i["target"]) else
           " (not listed as one-cancels-all with block: counted apart)")
        + (f", exits in flight {i['exits']}"
                                                  if i["exits"] else "")
        for i in ideas) + "".join(f"; order {ref} for {n} (not the bot's protection)"
                                  for ref, n in others.items())
    unsettled = [k for k in hand["unsettled"] if hand["executions"][k]["side"] == "SELL"]
    over = [i for i in ideas if i["sells"] > i["holds"]]
    if unsettled:
        todo = (f"reduce the stop AND the target of the idea you sold by hand by the shares sold "
                f"(in all {excess} too many here), or cancel both if you sold all it held; then "
                "attribute the sale (the alert \"Sale by hand not settled\" gives the command)")
    elif over:
        todo = "; ".join(
            (f"cancel idea {i['idea']}'s stop {i['stop_ref']} and target {i['target_ref']}"
             if i["holds"] == 0 else
             f"reduce idea {i['idea']}'s stop {i['stop_ref']} from {i['stop']} to {i['holds']} and "
             f"its target {i['target_ref']} from {i['target']} to {i['holds']}")
            for i in over)
        todo += (" (the bot reduces a target itself in its next cycle, but not a stop larger than "
                 "the position leaves room for: its check before any change of a stop refuses it; "
                 "reduce the stop in TWS)")
    else:
        todo = (f"the ledger holds more than the broker's {at_broker}: a sale outside the bot not "
                "seen by this session; see docs/RUNTIME.md (paper portfolio mode, a sale by hand)")
    out["problem"] = (f"the session's working sales ({total}) exceed the broker's position "
                      f"({at_broker}) by {excess}: {named}. If they all executed, the account "
                      f"would be short {excess}. In TWS: {todo}")
    return out


def alert_excess_sells(service, now: datetime) -> dict:
    """Each cycle (``refresh_exposure_halt``, the broker's position read now): the wrong order
    alerted while it lasts (``SELLS_ALERT``) and journaled when it starts, changes and ends. It
    holds new exposure through ``exposure_problem``. Sends nothing."""
    listed = {o.order_ref: o for o in service.broker.open_orders()}
    over = excess_sells(service, listed, hand_sales(service, listed, read=True))
    state = None if not over["excess"] else {"excess": over["excess"], "total": over["total"],
                                              "broker": over["broker"]}
    if service.store.get(SELLS_KEY) != state:
        service.store.put(SELLS_KEY, state, now)
        service.store.event(now, SELLS_SEEN, **(state or {"excess": 0}),
                            detail=over["problem"] or "")
    keep = set()
    if over["excess"]:
        keep.add(SELLS_ALERT)
        service.alerter.raise_(SELLS_ALERT, N.UNPROTECTED_POSITION,
                               "Working sales exceed the position: act in TWS",
                               f"{over['problem']}. No opening and no addition in any idea of "
                               "the session until they agree.", now)
    service.alerter.sweep(SELLS_ALERT, keep, now)
    return over


# ---------------------------------------------------------------------------- the count
def _ro(path: Path) -> sqlite3.Connection:
    """READ-ONLY (``mode=ro``: no file is created or written; the review's D6). The runtime's stores
    keep SQLite's rollback journal (their ``journal_mode`` is ``delete``, not WAL), so a read-only
    reader needs a shared lock and nothing else; while the service commits it waits up to five
    seconds (``timeout``) instead of failing at once. A journal a crash left hot cannot be rolled
    back by a reader: the read is refused (``sqlite3.Error``) until the service's next start
    recovers the store."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _t(value: str) -> datetime:
    return datetime.fromisoformat(value)


def count_round_trips(state_dir: str | Path) -> dict:
    """READS ONLY the campaign's runtime state directory (its execution journal and its service
    events). A COMPLETED round trip is an idea that was opened (an entry fill), held, and flat again
    (its ledger at zero after its last fill), and the ledger and the broker AGREEING after its end
    (no blocking discrepancy): the reconciliation in effect right after the end was clean, or the
    broker's read caught up, the first clean one after the end coming before any later fill of any
    idea. A later clean one after another trade never counts it (the review's D6: no "any later
    clean"). For each, which of the owner's four kinds it
    included: an OVERLAPPING idea (another idea held at the same time, any family), a REDUCTION (a
    partial exit filled), an AMENDMENT (a stop or target change applied at the broker), a RECONNECT
    (a service restart or a broker reconnect while it was held). An idea ENDED OR REDUCED BY THE
    OWNER'S ATTRIBUTION of a sale by hand (DECIDED 94: a fill ``ATTRIBUTED:<execution>:<idea>``)
    is a MANUAL INTERVENTION: reported on its own line, never among the completed round trips.
    Counts only: no level, no account, no post."""
    state = Path(state_dir)
    ex, rt = _ro(state / "execution.sqlite3"), _ro(state / "runtime.sqlite3")
    try:
        fills = ex.execute("SELECT f.exec_id, f.idea_id, f.role, f.side, f.quantity, "
                           "f.executed_at, "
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
                                              "reduction": False, "exit": None, "manual": False})
        signed = f["quantity"] if f["role"] == "ENTRY" else -f["quantity"]
        if idea["start"] is None and f["role"] == "ENTRY":
            idea["start"] = _t(f["executed_at"])
        idea["held"] += signed
        by_hand = str(f["exec_id"]).startswith(ATTRIBUTED_PREFIX)  # the owner's attribution
        idea["manual"] |= by_hand
        if f["role"] == "EXIT" and f["action"] == "REDUCE":
            idea["reduction"] = True
        if idea["held"] <= 0 and idea["start"] is not None:
            idea["end"] = _t(f["executed_at"])
            idea["exit"] = "a sale by hand (attributed)" if by_hand else {
                "EXIT": "publisher", "STOP": "stop", "TARGET": "target"}.get(
                f["role"], f["role"].lower())
    amended = {r["idea_id"] for r in intents if r["action"] == "MODIFY" and r["state"] == "APPLIED"}
    restarts = [_t(e["at"]) for e in events if (e["event"] == "SERVICE_START" and json.loads(
        e["detail"]).get("restart")) or e["event"] == "BROKER_RECONNECTED"]
    # the reconciliations as recorded (a record is written when the result changes). The review's
    # D6, no "any later clean": the one in effect right after an idea's end (the first recorded at
    # or after it, else the last before it) decides; when it disagreed, only the broker's read
    # catching up (its position read lags the fills) can still count the idea: the first clean one
    # after the end, with no fill of any idea in between (a later trade could make them agree)
    recs = [(_t(e["at"]), json.loads(e["detail"]).get("clean") is True) for e in events
            if e["event"] == RECONCILED]
    fill_times = [_t(f["executed_at"]) for f in fills]

    def clean_after(end: datetime) -> bool:
        after = [(t, clean) for t, clean in recs if t >= end]
        before = [clean for t, clean in recs if t < end]
        if after[0][1] if after else bool(before and before[-1]):
            return True
        caught_up = next((t for t, clean in after if clean), None)
        return caught_up is not None and not any(end < t <= caught_up for t in fill_times)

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
        agreed = flat and clean_after(end)
        stop = end or datetime.max.replace(tzinfo=start.tzinfo)
        kinds = {
            "overlapping": any(o_id != idea_id and o["start"] is not None and o["start"] < stop
                               and (o["end"] or datetime.max.replace(tzinfo=start.tzinfo)) > start
                               for o_id, o in life.items()),
            "reduction": idea["reduction"],
            "amendment": idea_id in amended,
            "reconnect": any(start <= t <= stop for t in restarts),
        }
        completed = bool(flat and agreed) and not idea["manual"]
        # held in the ledger while the broker holds less of the contract: ended outside the bot
        # (a sale by hand, say). Never counted, and never shown as simply open.
        disagrees = not flat and pos is not None and pos["symbol"] in above
        out_rows.append({"family": family, "completed": completed,
                         "ended_by": idea["exit"] if flat else None, "disagrees": disagrees,
                         "manual": idea["manual"], **{k: bool(v) for k, v in kinds.items()}})
        if completed:
            per_family[family]["completed"] += 1
            for k in KINDS:
                per_family[family][k] += int(kinds[k])
    done = sum(r["completed"] for r in out_rows)
    return {"target": TARGET_ROUND_TRIPS, "completed": done,
            "remaining": max(TARGET_ROUND_TRIPS - done, 0),
            "disagreeing": sum(r["disagrees"] for r in out_rows),
            "manual_interventions": sum(r["manual"] for r in out_rows),
            "per_family": {f: dict(v) for f, v in sorted(per_family.items())},
            "ideas": out_rows}


def held_ideas(state_dir: str | Path) -> list[dict]:
    """READS ONLY the runtime state directory's execution journal: each idea the ledger holds, what
    it holds and the references of its stop and target (the order reference TWS shows ends with
    them), for the owner's attribution of a sale by hand. No level, no account."""
    ex = _ro(Path(state_dir) / "execution.sqlite3")
    try:
        rows = ex.execute("SELECT idea_id, quantity, stop_ref, target_ref FROM exec_positions "
                          "WHERE quantity > 0 ORDER BY idea_id").fetchall()
    finally:
        ex.close()
    return [dict(r) for r in rows]


# THE FIRST SESSION'S EVIDENCE, read back (the review's round 6, section 5: the owner reads what the
# package's items rely on with a command; ``scripts/paper_portfolio_count.py --evidence``)
SESSION_EVIDENCE_EVENTS = (
    "SERVICE_START", "PAPER_SESSION_INPUTS", "PAPER_HALT", "BROKER_RECONNECT_ATTEMPT",
    "BROKER_RECONNECTED", "BROKER_IDENTITY_LOCKOUT", "PAPER_SIBLING_SECURED",
    "PAPER_SIBLING_NOT_SECURED", "PAPER_ENTRY_DEADLINE", "PAPER_ENTRY_CANCELLED_AT_DEADLINE",
    SIZED, SIZE_HELD, RECONCILED, EXPOSURE_HALTED, EXPOSURE_LIFTED, STOP_KEPT, STOP_KEPT_CLEARED,
    ALLOCATION_JOURNALED, RUNAWAY_PROTECTION, *EVIDENCE.values(), EVIDENCE_PROBLEM)
CORE_EVIDENCE_EVENTS = (
    "INTENT_RECORDED", "SUBMIT", "ACK", "FILL", "SUBMIT_ERROR", "CANCEL_CONFIRMED",
    "CANCEL_UNCONFIRMED", "CANCEL_FAILED", "PROTECTIVE_CANCELLED", "PROTECTIVE_CANCELLED_FAILED",
    "PROTECTIVE_RESIZED", "PROTECTIVE_RESIZE_FAILED", "PROTECTIVE_STOP_REPLACE_SUBMIT",
    "PROTECTIVE_TARGET_NOT_REPLACED", "EXIT_STOP_CANCELLED", "EXIT_PRICED_AFTER_NETTING",
    "EXIT_UNFILLED_CANCELLED", "EXIT_EXPIRY_CANCEL_REQUESTED")
_EVIDENCE_KEYS = ("order_ref", "kind", "frame", "age_seconds", "age_seconds_measured_after_the_check",
                  "limit_seconds", "room_seconds", "slack_ms_measured_after_the_check", "deadline",
                  "clean", "quantity", "price", "reason", "error", "status", "stop_ref", "code",
                  "counts", "experiment", "mapping_sha256", "reads", "role", "side", "orders")


def evidence_report(state_dir: str | Path) -> dict:
    """READS ONLY the runtime state directory (its service events and the execution core's
    journal, opened read-only): the first session's evidence records and the events the package's
    items rely on, by idea (``session`` for those of no idea), in the order they were written.
    No level, no account, no post."""
    state = Path(state_dir)
    rt, ex = _ro(state / "runtime.sqlite3"), _ro(state / "execution.sqlite3")
    try:
        events = rt.execute("SELECT seq, at, event, detail FROM service_events ORDER BY seq"
                            ).fetchall()
        journal = ex.execute("SELECT seq, at, order_ref, idea_id, event, detail FROM exec_journal "
                             "ORDER BY seq").fetchall()
    finally:
        rt.close()
        ex.close()
    out: dict[str, list[dict]] = defaultdict(list)
    for e in events:
        if e["event"] not in SESSION_EVIDENCE_EVENTS:
            continue
        detail = json.loads(e["detail"])
        out[detail.get("idea_id") or "session"].append(
            {"at": e["at"], "source": "service", "event": e["event"],
             **{k: detail[k] for k in _EVIDENCE_KEYS if k in detail}})
    for e in journal:
        if e["event"] not in CORE_EVIDENCE_EVENTS:
            continue
        detail = json.loads(e["detail"])
        out[e["idea_id"] or "session"].append(
            {"at": e["at"], "source": "core", "event": e["event"], "order_ref": e["order_ref"],
             **{k: detail[k] for k in _EVIDENCE_KEYS if k in detail and k != "order_ref"}})
    return {k: sorted(v, key=lambda r: r["at"]) for k, v in sorted(out.items())}


def render_evidence(report: dict) -> str:
    """The evidence as text: one block per idea (the session's own first), one line per record.
    A record's fields stand after its event's name; no market's name beside its numbers."""
    if not report:
        return "no evidence recorded"
    lines = []
    for idea in sorted(report, key=lambda k: (k != "session", k)):
        lines.append("the session" if idea == "session" else f"idea {idea}")
        for r in report[idea]:
            fields = ", ".join(f"{k}={v}" for k, v in r.items()
                               if k not in ("at", "source", "event"))
            lines.append(f"  {r['at']}  {r['source']:7}  {r['event']}"
                         + (f": {fields}" if fields else ""))
    return "\n".join(lines)


def render_held(ideas: list[dict]) -> str:
    if not ideas:
        return "no idea is held"
    lines = []
    for r in ideas:
        lines.append(f"idea {r['idea_id']}.")
        lines.append(f"  holds {r['quantity']}; its stop's reference ends with {r['stop_ref']}; "
                     f"its target's with {r['target_ref'] or 'none (no target)'}")
    return "\n".join(lines)


def render_count(report: dict) -> str:
    """The count as text. A family's name stands on a line of its own and the counts on the next
    (the documents' rule: never a market's name beside two or more numbers in one sentence)."""
    lines = [(f"completed round trips: {report['completed']} of {report['target']} "
              f"({report['remaining']} to go)")]
    if report.get("manual_interventions"):
        lines.append(f"  MANUAL INTERVENTIONS, never counted: {report['manual_interventions']} "
                     "idea(s) ended or reduced by a sale by hand the owner attributed")
    if report.get("disagreeing"):
        lines.append(f"  NOT COUNTED: {report['disagreeing']} idea(s) the ledger still holds while "
                     "the broker does not (ended outside the bot, a sale by hand?): attributed "
                     "the same day, each becomes a manual intervention; after that day nothing "
                     "settles it (docs/RUNTIME.md, paper portfolio mode, a sale by hand)")
    for family, row in report["per_family"].items():
        lines.append(f"  family {family}.")
        lines.append("    " + "; ".join([f"completed: {row['completed']}",
                                         *(f"{k}: {row[k]}" for k in KINDS)]))
    for n, r in enumerate(report["ideas"], 1):
        kinds = ", ".join(k for k in KINDS if r[k]) or "none of the four"
        state = (f"completed, ended by {r['ended_by']}" if r["completed"]
                 else ("a manual intervention, not counted: ended by a sale by hand (attributed)"
                       if r["ended_by"] else "a manual intervention, not counted: reduced by a "
                       "sale by hand (attributed)") if r.get("manual")
                 else "flat, not yet reconciled" if r["ended_by"]
                 else "held by the ledger, not by the broker: not counted"
                 if r.get("disagrees") else "open")
        lines.append(f"  idea {n}.")
        lines.append(f"    family {r['family']}; {state}; {kinds}")
    return "\n".join(lines)


__all__ = ["ADD_NOT_HELD", "ALLOCATION_ALERT", "ALLOCATION_JOURNALED", "ALLOCATION_NOT_JOURNALED",
           "CORE_EVIDENCE_EVENTS", "EVIDENCE", "EVIDENCE_PROBLEM", "EXPOSURE_HALT",
           "EXPOSURE_HALTED", "EXPOSURE_LIFTED", "HAND_ALERT", "HAND_HALT", "HAND_SEEN",
           "HAND_SETTLED", "KINDS", "PROTECTION_EXCEPTIONS", "RECONCILED", "RUNAWAY_PROTECTION",
           "RUNAWAY_PROTECTION_ALERT", "SAME_DAY", "SELLS_ALERT", "SELLS_HALT", "SELLS_SEEN",
           "SESSION_EVIDENCE_EVENTS", "SIZED", "SIZE_HELD", "SIZE_ZERO", "STOP_KEPT",
           "STOP_KEPT_CLEARED", "TARGET_ALERT", "TARGET_NOT_REPLACED", "TARGET_ROUND_TRIPS",
           "alert_excess_sells", "alert_protection_refused", "anchor_limits", "attribute_command",
           "attributions_applied", "attributions_waiting", "count_round_trips", "evidence_report",
           "excess_sells", "exposure_problem", "hand_close_limit", "hand_sales", "held_ideas",
           "idea_flat", "idea_holdings", "journal_allocations", "journal_evidence",
           "protection_gaps", "record_reconciliation", "reduction_pending",
           "refresh_exposure_halt", "render_count", "render_evidence", "render_held",
           "runaway_note", "settle_hand_sales", "size_openings", "waiting_attributions"]
