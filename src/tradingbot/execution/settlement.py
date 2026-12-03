"""Operator settlement: a human records what they established at the broker. Nothing here sends,
amends or cancels an order; every function only reads the broker and writes the store. A
settlement reads with ``sync(record_only=True)`` and leaves protective upkeep (sizing or cancelling
protective orders, cancels under the halt) to the next normal cycle. ``lift_verified_blocks`` and
``clear_exception`` run inside the normal cycle and use its full sync, which may resize or cancel
protective orders and cancel working entries under the halt (risk-reducing only).

* ``settle_intent``: an intent of unknown outcome (RECORDED / UNRESOLVED; an entry or add is never
  resent, so past the lookup horizon only a human can end it) is settled as exactly one of
  NOT_AT_BROKER, FILLED (quantity and average price) or CANCELLED. The ledger moves exactly as it
  would from a broker execution (``ExecutionStore.apply_fill``, under a unique ``OPERATOR:<id>``
  execution id), so a declared fill creates the position and its protection must then be confirmed
  at the broker like any other fill. A settlement that contradicts what the broker shows now is
  refused (the order or a fill is visible, a limit was violated, the resulting follower position
  cannot match the broker's).
* ``clear_exception``: a CLEAR-class record (LEDGER_REVERSAL, SETTLED_INTENT_CONTRADICTED,
  PARTIAL_GROUP) closes only when a full sync and reconciliation made now show the contract clean
  (the record's own reconciliation line excepted).
* ``acknowledge_exception``: an informational record that blocks no exposure.
* ``lift_verified_blocks``: a settled intent leaves OPERATOR_SETTLEMENT_UNVERIFIED open, which
  blocks new exposure in its contract until a full successful sync and reconciliation show no
  blocking discrepancy there. Only that evidence resolves it, and never in the call that records
  the settlement. A NOT_AT_BROKER or CANCELLED settlement needs, AFTER it, the evidence rule the
  core uses before resending an exit: the settle period elapsed and at least
  ``exit_no_trace_lookups`` consecutive no-trace lookups (open orders, executions, completed
  orders) spread over that period, then a clean reconciliation of the contract (review F1). Broker
  evidence for such an intent later is a contradiction (``SETTLED_INTENT_CONTRADICTED``, see
  ``ExecutionCoordinator._settlement_contradictions``), never a normal adoption.

Every action, applied or refused, is journaled append-only in ``exec_journal`` with its time,
request id and the state before and after, and the operator's note itself (the operator's own
words, never publisher content) with its SHA-256 (review note d), so the reasoning survives the
loss of the operator queue.
"""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal, InvalidOperation

from pydantic import Field

from tradingbot.execution import operator_catalog as cat
from tradingbot.execution.broker import TERMINAL_STATUSES, BrokerError, OrderSide, OrderStatus
from tradingbot.execution.coordinator import (
    COMPLETED_LOOKBACK,
    DECLARED_FILL_FROM_EARLIER_VERSION,
    EARLIER_DECLARATION_REBASED,
    ENTRY_STATE_UNKNOWN,
    OPERATOR_EXECUTION_ATTRIBUTED,
    OPERATOR_RELEASE_ATTESTED,
    OPERATOR_SETTLEMENT_UNVERIFIED,
    SETTLED_INTENT_CONTRADICTED,
    SETTLED_WITHOUT_FILL_REASONS,
    UNKNOWN_OUTCOME_BEYOND_LOOKUP_HORIZON,
    UNKNOWN_OUTCOME_ENTRY_NOT_RESENT,
    UNKNOWN_OUTCOME_EXIT_NOT_RESENT,
    ExecutionCoordinator,
    _contract_from,
)
from tradingbot.execution.reconcile import DiscrepancyKind
from tradingbot.execution.store import (
    DECLARED_RULE,
    UNRESOLVED_STATES,
    Intent,
    IntentState,
    OrderRow,
    Role,
)
from tradingbot.models import Action, PositionSide, StrictModel

# The intent-outcome exceptions a settlement ends (they describe the outcome now declared).
SETTLED_KINDS = (
    UNKNOWN_OUTCOME_ENTRY_NOT_RESENT,
    UNKNOWN_OUTCOME_BEYOND_LOOKUP_HORIZON,
    ENTRY_STATE_UNKNOWN,
    UNKNOWN_OUTCOME_EXIT_NOT_RESENT,  # default exit mode, review S2
)
MIN_NOTE_CHARS = 8
# A FILLED declaration the broker's executions do not cover yet may be corrected once: still
# partly evidenced (PARTIAL), or kept after its order ended with fewer executions than declared
# because the broker's confirmed position agreed with the declaration (KEPT).
CORRECTABLE_STATES = ("PARTIAL", "KEPT")


def _correctable(declared: dict) -> bool:
    """A declaration the operator may correct with the order's total: PARTIAL or KEPT, or one an
    earlier version recorded and did not finish (DECLARED or PARTIAL without this version's
    mark), which the correction re-bases under this version's rule (correction 1, item 4)."""
    if declared["declared_state"] in CORRECTABLE_STATES:
        return True
    return declared.get("declared_rule") is None and declared["declared_state"] == "DECLARED"


class OperatorResult(StrictModel):
    status: str  # APPLIED | REFUSED
    reasons: list[str] = Field(default_factory=list)
    before: dict = Field(default_factory=dict)
    after: dict = Field(default_factory=dict)
    lifted: list[int] = Field(default_factory=list)  # exception ids resolved by verification


def note_digest(note: str) -> str:
    return hashlib.sha256(note.encode()).hexdigest()


def _sign(side: str | None) -> int:
    return 1 if side == OrderSide.BUY.value else -1


def _contract_key(coord: ExecutionCoordinator, intent: Intent) -> str:
    pos = coord.store.position(intent.idea_id)
    asset = pos.asset_class if pos else None
    if intent.contract_key or asset is None:
        return intent.contract_key or f"SYMBOL:{intent.symbol}"
    return coord._key_of(intent.symbol, asset, None)


def _ideas_in(coord: ExecutionCoordinator, key: str) -> list:
    return [
        p for p in coord.store.positions()
        if coord._key_of(p.symbol, p.asset_class, p.contract_key) == key
    ]


def _state(coord: ExecutionCoordinator, intent_ref: str | None, idea_id: str | None) -> dict:
    out: dict = {}
    if intent_ref:
        i = coord.store.intent(intent_ref)
        if i is not None:
            out["intent"] = {
                "state": i.state.value, "attempts": i.attempts, "reasons": i.reasons,
                "filled": coord.store.filled_quantity(i.order_ref),
            }
    if idea_id:
        p = coord.store.position(idea_id)
        if p is not None:
            out["position"] = {
                "quantity": p.quantity, "status": p.status, "protection": p.protection,
                "avg_price": p.avg_price,
            }
        out["open_exceptions"] = sorted(
            e.kind for e in coord.store.exceptions(open_only=True) if e.idea_id == idea_id
        )
    return out


def _already_done(coord: ExecutionCoordinator, request_id, action: str, target: str,
                  outcome: str) -> OperatorResult | None:
    """The recorded result of this request (a crash between the journal and the queue result).
    Matched on the request's globally unique id AND its action, target and outcome (review F3):
    the same id with anything else is refused, never answered with another request's result."""
    for e in coord.store.journal():
        if not e.event.startswith("OPERATOR_") or e.detail.get("request_id") != request_id:
            continue
        if e.detail.get("part_of"):
            # A row a release or an attribution wrote inside its own transaction (the settlement
            # a release makes, one row per execution attributed): the request's result is its
            # own OPERATOR_ row, written in the same transaction.
            continue
        same = (e.detail.get("action"), e.detail.get("target"), e.detail.get("outcome")) == (
            action, str(target), outcome)
        if not same:
            return OperatorResult(status="REFUSED", reasons=["REQUEST_ID_CONFLICT"])
        return OperatorResult(
            status=e.detail.get("status", "APPLIED"), reasons=e.detail.get("reasons", []),
            before=e.detail.get("before", {}), after=e.detail.get("after", {}),
        )
    return None


def _refuse(coord, request_id, action, reasons, *, order_ref=None, idea_id=None, before=None,
            operator="", note="", target="", outcome="",
            event="OPERATOR_ACTION_REFUSED") -> OperatorResult:
    """Journal a refused request (``event``: the two releases journal a refusal under their own
    fixed event name with status REFUSED, the owner's decision 62 point 2)."""
    before = before if before is not None else _state(coord, order_ref, idea_id)
    coord.store.log(
        coord.clock(), event, order_ref=order_ref, idea_id=idea_id,
        request_id=request_id, action=action, target=str(target), outcome=outcome,
        status="REFUSED", reasons=reasons, before=before, after=before, operator=operator,
        note=note, note_sha256=note_digest(note),
    )
    return OperatorResult(status="REFUSED", reasons=reasons, before=before, after=before)


def _basic_problems(confirmation: str, expected: str, note: str) -> list[str]:
    problems = []
    if confirmation.strip() != expected:
        problems.append("CONFIRMATION_MISMATCH")
    if len(note.strip()) < MIN_NOTE_CHARS:
        problems.append("OPERATOR_NOTE_REQUIRED")
    return problems


# ============================================================================ settlement


def settle_intent(
    coord: ExecutionCoordinator,
    *,
    request_id: str,
    order_ref: str,
    outcome: str,
    confirmation: str,
    note: str,
    operator: str,
    quantity: int | None = None,
    avg_price: str | None = None,
) -> OperatorResult:
    """Settle one intent of unknown outcome from what the operator established at the broker."""
    done = _already_done(coord, request_id, cat.SETTLE, order_ref, outcome)
    if done is not None:
        return done
    declared = coord.store.declared_fill(order_ref)
    if outcome == "FILLED" and declared is not None and _correctable(declared):
        return _correct_declaration(coord, request_id, order_ref, declared, confirmation, note,
                                    operator, quantity, avg_price)
    intent = coord.store.intent(order_ref)
    idea = intent.idea_id if intent else None
    refuse = lambda reasons, before=None: _refuse(
        coord, request_id, cat.SETTLE, reasons, order_ref=order_ref, idea_id=idea,
        before=before, operator=operator, note=note, target=order_ref, outcome=outcome,
    )
    problems = _basic_problems(
        confirmation, cat.settle_phrase(order_ref, outcome, quantity, avg_price), note
    )
    if outcome not in cat.SETTLEMENT_OUTCOMES:
        problems.append("UNKNOWN_OUTCOME")
    if intent is None:
        return refuse([*problems, "INTENT_UNKNOWN"])
    if intent.state not in UNRESOLVED_STATES:
        problems.append(f"INTENT_NOT_UNRESOLVED:{intent.state.value}")
    if intent.action == Action.MODIFY:
        problems.append("MODIFY_SETTLES_FROM_BROKER_EVIDENCE")
    if coord.settlement_record(order_ref) is not None:
        problems.append("ALREADY_SETTLED_BY_OPERATOR")
    price: Decimal | None = None
    if outcome == "FILLED":
        try:
            price = Decimal(str(avg_price)) if avg_price is not None else None
        except (InvalidOperation, ValueError):
            price = None
        if price is None or not price.is_finite() or price <= 0:
            problems.append("FILL_PRICE_REQUIRED")
        if quantity is None or quantity <= 0:
            problems.append("FILL_QUANTITY_REQUIRED")
    elif quantity is not None or avg_price is not None:
        problems.append("QUANTITY_OR_PRICE_ONLY_WITH_FILLED")
    if problems:
        return refuse(problems)
    before = _state(coord, order_ref, idea)

    # Broker evidence first: everything visible is recorded (fills of every known ref); nothing is
    # sent, amended or cancelled by this call (review note a).
    if not coord.sync(record_only=True):
        return refuse(["BROKER_UNREADABLE"], before)
    try:
        open_orders = coord.broker.open_orders()
        executions = coord.broker.executions()
        completed = coord.broker.completed_orders()
        broker_positions = coord.broker.positions()
    except BrokerError:
        coord.mark_broker_unreadable("operator settlement", BrokerError("read failed"))
        return refuse(["BROKER_UNREADABLE"], before)
    intent = coord.store.intent(order_ref)
    if intent.state not in UNRESOLVED_STATES:
        return refuse([f"SETTLED_FROM_BROKER_EVIDENCE:{intent.state.value}"], before)
    rows = coord.store.orders(order_ref)
    refs = {r.order_ref for r in rows}
    working = sorted(o.order_ref for o in open_orders if o.order_ref in refs)
    own_fills = [f for f in executions if f.order_ref == order_ref]
    done_rows = {o.order_ref: o for o in completed if o.order_ref in refs}
    applied = coord.store.filled_quantity(order_ref)
    if outcome == "NOT_AT_BROKER":
        if working or own_fills or done_rows:
            return refuse(
                [f"BROKER_SHOWS_ORDER:{','.join(sorted(set(working) | set(done_rows)))}"
                 + (":FILLS" if own_fills else "")], before)
        if applied:
            return refuse([f"LEDGER_HAS_FILLS_OF_THIS_ORDER:{applied}"], before)
    elif order_ref in working:
        # Visible: the coordinator adopts it from broker evidence; nothing to declare.
        return refuse([f"BROKER_SHOWS_ORDER_WORKING:{order_ref}"], before)
    if outcome == "CANCELLED":
        entry_done = done_rows.get(order_ref)
        if own_fills or (entry_done is not None and entry_done.status == OrderStatus.FILLED):
            return refuse(["BROKER_SHOWS_FILLS"], before)
        if working and not applied:  # an unfilled cancelled entry leaves no child working
            return refuse([f"BROKER_SHOWS_CHILD_WORKING:{','.join(working)}"], before)
    if outcome == "FILLED":
        entry_done = done_rows.get(order_ref)
        if entry_done is not None and entry_done.filled_quantity == 0 and entry_done.status in (
            OrderStatus.CANCELLED, OrderStatus.API_CANCELLED, OrderStatus.REJECTED,
            OrderStatus.INACTIVE,
        ):
            return refuse([f"BROKER_SHOWS_NOT_FILLED:{entry_done.status.value}"], before)
        problems = _fill_problems(coord, intent, quantity, price, applied)
        if problems:
            return refuse(problems, before)
    declared = (quantity or 0) if outcome == "FILLED" else applied
    contradiction = _position_contradiction(
        coord, intent, declared - applied, broker_positions, outcome
    )
    if contradiction:
        return refuse([contradiction], before)

    _apply_settlement(coord, intent, rows, outcome, declared - applied, price, request_id,
                      operator, note, before)
    # Read and record only: the next normal cycle sizes and confirms protection exactly as after
    # a broker fill (a declared fill with no confirmed stop opens UNPROTECTED_POSITION then), and
    # its verification pass is the earliest a block can lift (review F1, note a).
    after = _state(coord, order_ref, idea)
    return OperatorResult(status="APPLIED", before=before, after=after, lifted=[])


def _correct_declaration(coord, request_id, order_ref, declared, confirmation, note, operator,
                         quantity, avg_price) -> OperatorResult:
    """Review F10: the one second settlement allowed. A FILLED declaration the broker evidences
    only in part may be corrected by a new FILLED settlement naming the true total: never below
    what the broker's executions already show, never above the order, and never one the broker's
    position contradicts. One that gives an exit's declared shares back needs the broker's
    position to hold them without another intent of unknown outcome having filled (correction
    2, as the evidence pass's gate). It only changes what the declaration still counts; the
    block lifts only when the broker's executions then cover it.

    Correction 1, item 4: it is also how the operator deals with a declaration an earlier version
    recorded and did not finish (DECLARED_FILL_FROM_EARLIER_VERSION): the broker's executions of
    the order that are held meanwhile count as shown (never below them), the row is re-based
    under this version's rule (the total as ``declared_quantity``, the mark) in the same
    transaction as its journal row, and the record resolves; the held executions are then
    applied by the next sync and replace the rest. Accepted only if the follower position the
    broker's position must then equal agrees with it."""
    intent = coord.store.intent(order_ref)
    idea = intent.idea_id
    refuse = lambda reasons, before=None: _refuse(
        coord, request_id, cat.SETTLE, reasons, order_ref=order_ref, idea_id=idea,
        before=before, operator=operator, note=note, target=order_ref, outcome="FILLED",
    )
    problems = _basic_problems(
        confirmation, cat.settle_phrase(order_ref, "FILLED", quantity, avg_price), note
    )
    try:
        price = Decimal(str(avg_price)) if avg_price is not None else None
    except (InvalidOperation, ValueError):
        price = None
    if price is None or not price.is_finite() or price <= 0:
        problems.append("FILL_PRICE_REQUIRED")
    if quantity is None or quantity <= 0:
        problems.append("FILL_QUANTITY_REQUIRED")
    if problems:
        return refuse(problems)
    before = _state(coord, order_ref, idea)
    if not coord.sync(record_only=True):
        return refuse(["BROKER_UNREADABLE"], before)
    try:
        broker_positions = coord.broker.positions()
        executions = coord.broker.executions()
    except BrokerError:
        coord.mark_broker_unreadable("operator settlement", BrokerError("read failed"))
        return refuse(["BROKER_UNREADABLE"], before)
    declared = coord.store.declared_fill(order_ref)
    if not _correctable(declared):
        return refuse([f"DECLARATION_ALREADY_{declared['declared_state']}"], before)
    earlier = declared["declared_rule"] is None
    got = sum(f["quantity"] for f in coord.store.evidenced_fills(order_ref))
    # Executions of the order the broker shows that the ledger has not applied (held for an
    # earlier version's declaration; none otherwise, the sync above applied them): they will
    # replace the declared rest, so the total is never below them either.
    waiting = sum(f.quantity for f in executions
                  if f.order_ref == order_ref and not coord.store.has_fill(f.exec_id))
    if quantity < got + waiting:
        problems.append(f"CORRECTION_BELOW_BROKER_EVIDENCE:{quantity}<{got + waiting}")
    if quantity > intent.quantity:
        problems.append(f"FILL_EXCEEDS_ORDER:{quantity}>{intent.quantity}")
    contract = _contract_from(intent.contract)
    if contract is not None and not contract.on_tick(price):
        problems.append("FILL_PRICE_OFF_TICK")
    if problems:
        return refuse(problems, before)
    counted = got + declared["quantity"]
    if intent.action in (Action.REDUCE, Action.CLOSE):
        # Correction 1 (the review's floor): a correction raising an exit's total beyond what the
        # idea holds would take the ledger through zero; refused as a first settlement is.
        pos = coord.store.position(idea)
        if pos is None or quantity - counted > pos.quantity:
            return refuse(["EXIT_FILL_EXCEEDS_FOLLOWER_POSITION"], before)
    contradiction = _position_contradiction(
        coord, intent, quantity - counted, broker_positions, "FILLED",
        gives_back=intent.action in (Action.REDUCE, Action.CLOSE) and quantity < counted)
    if contradiction:
        return refuse([contradiction], before)
    now = coord.clock()
    extra = {"rebased": True, "waiting": waiting} if earlier else {}
    with coord.store.tx() as c:
        coord.store.set_declared_remainder(declared["exec_id"], max(quantity - got, 0),
                                           "PARTIAL", now, declared_quantity=quantity,
                                           price=str(price), rule=DECLARED_RULE, c=c)
        coord.store.log(
            now, "OPERATOR_SETTLEMENT_CORRECTED", order_ref=order_ref, idea_id=idea, c=c,
            request_id=request_id, action=cat.SETTLE, target=order_ref, outcome="FILLED",
            status="APPLIED", declared_before=declared["declared_quantity"],
            declared_quantity=quantity, declared_price=str(price), evidenced=got, before=before,
            operator=operator, note=note, note_sha256=note_digest(note),
            rule="a partly evidenced FILLED declaration corrected; lifts only on broker evidence",
            **extra,
        )
        if earlier and coord.store.resolve_exceptions(
                now, DECLARED_FILL_FROM_EARLIER_VERSION, idea_id=idea, order_ref=order_ref, c=c):
            coord.store.log(now, EARLIER_DECLARATION_REBASED, order_ref=order_ref, idea_id=idea,
                            c=c, request_id=request_id, declared_quantity=quantity,
                            waiting=waiting,
                            rule="the operator's total re-based the earlier version's "
                            "declaration under this version's rule")
    return OperatorResult(status="APPLIED", before=before, after=_state(coord, order_ref, idea))


def _fill_problems(coord, intent: Intent, quantity: int, price: Decimal, applied: int) -> list[str]:
    out = []
    contract = _contract_from(intent.contract)
    if quantity > intent.quantity:
        out.append(f"FILL_EXCEEDS_ORDER:{quantity}>{intent.quantity}")
    if quantity < applied:
        out.append(f"FILL_BELOW_APPLIED_FILLS:{quantity}<{applied}")
    if contract is not None:
        if not contract.on_increment(quantity):
            out.append("QUANTITY_OFF_INCREMENT")
        if not contract.on_tick(price):
            out.append("FILL_PRICE_OFF_TICK")
    limit = Decimal(intent.limit_price) if intent.limit_price else None
    if limit is not None and intent.order_type == "LMT":
        buy = intent.side == OrderSide.BUY.value
        if (buy and price > limit) or (not buy and price < limit):
            out.append(f"FILL_PRICE_VIOLATES_LIMIT:{price}:{limit}")
    if intent.action in (Action.REDUCE, Action.CLOSE):
        pos = coord.store.position(intent.idea_id)
        if pos is None or quantity - applied > pos.quantity:
            out.append("EXIT_FILL_EXCEEDS_FOLLOWER_POSITION")
    return out


def _position_contradiction(coord, intent: Intent, delta: int, broker_positions, outcome,
                            gives_back: bool = False) -> str:
    """After the settlement the follower's net position in the contract must be one the broker can
    be holding: equal to the broker's, allowing only for other intents of unknown outcome there.
    ``gives_back`` (correction 2: a correction giving an exit's declared shares back): such an
    intent that would explain a broker position short of the follower's counts only as possibly
    filled, never as filled, so the broker's position must hold the follower's without it; the
    refusal names those intents (their outcome first, then the correction again)."""
    key = _contract_key(coord, intent)
    ledger = sum(
        (1 if p.position_side == PositionSide.LONG else -1) * p.quantity
        for p in _ideas_in(coord, key)
    )
    after = ledger + _sign(intent.side) * delta
    lo = hi = 0
    possibly = []  # the intents whose fill alone could explain a broker short of ``after``
    for other in coord.store.intents(UNRESOLVED_STATES):
        if other.order_ref == intent.order_ref or other.action == Action.MODIFY:
            continue
        if _contract_key(coord, other) != key:
            continue
        left = max(other.quantity - coord.store.filled_quantity(other.order_ref), 0)
        signed = _sign(other.side) * left
        lo, hi = lo + min(0, signed), hi + max(0, signed)
        if signed * (after - ledger) < 0:
            possibly.append(other.order_ref)
    broker = sum(p.quantity for p in broker_positions if p.contract.contract_key == key)
    if not (after + lo <= broker <= after + hi):
        return f"BROKER_POSITION_CONTRADICTS_{outcome}:follower_after={after},broker={broker}"
    if gives_back and (broker - after) * (after - ledger) < 0:
        return (f"BROKER_POSITION_HOLDS_IT_ONLY_IF_FILLED:{','.join(possibly)}:"
                f"follower_after={after},broker={broker}")
    return ""


def _unverified_text(coord, intent, request_id, outcome) -> str:
    """The OPERATOR_SETTLEMENT_UNVERIFIED record a settlement opens. Default exit mode, an exit
    settled without a fill (the owner's decision 61, point 3): the record also says that the exit
    may still work, what a hand sale risks, and the release that ends it. Every other settlement
    keeps its text unchanged (the bounded mode included)."""
    text = (f"operator request {request_id} settled {intent.order_ref} as {outcome}; new "
            "exposure in this contract stays blocked until a full broker sync and "
            "reconciliation show it clean")
    if coord.config.exit_validity_seconds is not None or outcome == "FILLED" \
            or intent.action not in (Action.REDUCE, Action.CLOSE) or intent.attempts == 0:
        return text  # (attempts 0: never submitted, nothing of it can be at the broker)
    unfilled = max(intent.quantity - coord.store.filled_quantity(intent.order_ref), 0)
    return text + (
        f", and until the broker's own records show that {intent.order_ref} ended (a terminal "
        "record for each order sent under it) or you release it. Until then it may still sell "
        f"(or buy) up to {unfilled} {intent.symbol} at the broker: shares you sell by hand meanwhile "
        f"can be sold a second time by it, and the account would go short by up to {unfilled}. "
        "Find the order at the broker (all clients) and cancel it if it works; once you have "
        "checked that it is absent for every client, type "
        f"{cat.release_phrase(intent.order_ref)}. If you already sold by hand, attribute your "
        f"executions to the idea first ({cat.attribute_hint(intent.idea_id)})")


def _apply_settlement(coord, intent, rows, outcome, fill_qty, price, request_id, operator, note,
                      before, *, c=None, part_of: str | None = None) -> None:
    """One transaction: the declared fill (through ``apply_fill``), the intent's final state, its
    order rows, the outcome exceptions it ends, the verification block it opens, the journal.
    ``c``: inside the caller's transaction (a release settles an exit of unknown outcome in the
    same transaction as its attestation); ``part_of``: that caller's action, on the journal row."""
    if c is None:
        with coord.store.tx() as conn:
            _apply_settlement(coord, intent, rows, outcome, fill_qty, price, request_id,
                              operator, note, before, c=conn, part_of=part_of)
        return
    store = coord.store
    now = coord.clock()
    entry_row = next(r for r in rows if r.order_ref == intent.order_ref)
    # Read through the caller's transaction (correction 1): what it has written for the order
    # already counts (before, another connection read the committed state only).
    total = c.execute("SELECT COALESCE(SUM(quantity),0) FROM exec_fills WHERE order_ref=?",
                      (intent.order_ref,)).fetchone()[0] + fill_qty
    if outcome == "FILLED":
        state = IntentState.FILLED if total >= intent.quantity else IntentState.CANCELLED
        entry_status = OrderStatus.FILLED.value if state == IntentState.FILLED else "Cancelled"
    else:
        state = IntentState.CANCELLED
        entry_status = "NotAtBroker" if outcome == "NOT_AT_BROKER" else "Cancelled"
    reason = f"OPERATOR_SETTLED_{outcome}"
    unverified = _unverified_text(coord, intent, request_id, outcome)
    extra = {"part_of": part_of} if part_of else {}
    if fill_qty > 0:
        # the declaration keeps the operator's TOTAL for the order (the broker's
        # executions applied before it included), so that they never replace any of it.
        store.apply_fill(
            exec_id=f"OPERATOR:{request_id}", order=entry_row, quantity=fill_qty,
            price=price, executed_at=now, at=now, c=c, declared=True, declared_total=total,
        )
    c.execute(
        "UPDATE exec_intents SET state=?, broker_status=?, reasons=?, updated_at=? "
        "WHERE order_ref=?",
        (state.value, "OperatorSettled", json.dumps([reason]), now.isoformat(),
         intent.order_ref),
    )
    c.execute(
        "UPDATE exec_orders SET status=?, updated_at=? WHERE order_ref=?",
        (entry_status, now.isoformat(), intent.order_ref),
    )
    if outcome != "FILLED":  # no bracket child of an entry that never filled can work
        c.execute(
            "UPDATE exec_orders SET status=?, updated_at=? WHERE intent_ref=? AND role IN "
            "(?,?,?) AND status IN ('Recorded','Unknown')",
            (entry_status, now.isoformat(), intent.order_ref, Role.STOP.value,
             Role.TARGET.value, Role.BACKSTOP.value),
        )
    pos = c.execute(
        "SELECT quantity, status FROM exec_positions WHERE idea_id=?", (intent.idea_id,)
    ).fetchone()
    if intent.action == Action.OPEN and pos is not None and pos["quantity"] == 0 \
            and pos["status"] == "PENDING":
        c.execute(
            "UPDATE exec_positions SET status='NOT_FILLED', updated_at=? WHERE idea_id=?",
            (now.isoformat(), intent.idea_id),
        )
    ended = []
    for kind in SETTLED_KINDS:
        cur = c.execute(
            "UPDATE exec_exceptions SET resolved_at=? WHERE kind=? AND order_ref=? "
            "AND resolved_at IS NULL",
            (now.isoformat(), kind, intent.order_ref),
        )
        if cur.rowcount:
            ended.append(kind)
    c.execute(
        "INSERT INTO exec_exceptions (at,kind,idea_id,order_ref,detail) VALUES (?,?,?,?,?)",
        (now.isoformat(), OPERATOR_SETTLEMENT_UNVERIFIED, intent.idea_id, intent.order_ref,
         unverified),
    )
    store.log(
        now, "OPERATOR_SETTLEMENT", order_ref=intent.order_ref, idea_id=intent.idea_id, c=c,
        request_id=request_id, action=cat.SETTLE, target=intent.order_ref,
        status="APPLIED", outcome=outcome,
        declared_quantity=total if outcome == "FILLED" else 0, declared_filled=total,
        declared_price=str(price) if price is not None else None,
        fill_applied=fill_qty, intent_state=state.value, exceptions_ended=ended,
        before=before, operator=operator, note=note, note_sha256=note_digest(note),
        rule="operator declaration after checking the broker; ledger moved as by a fill",
        **extra,
    )


# ============================================================================ operator releases
#
# The owner's decision 61, point 3, in the default exit mode only. Both calls follow this module's
# contract: they read the broker and write the store, they send, amend and cancel nothing, and the
# next normal cycle does the protective upkeep. Both are idempotent on ``request_id`` (``_already_
# done``) and journal one OPERATOR_ row, applied or refused, with the state before and after.


def _state_c(c, order_ref: str | None, idea_id: str | None) -> dict:
    """``_state`` read through the caller's transaction (what it has written included)."""
    out: dict = {}
    if order_ref:
        i = c.execute("SELECT state, attempts, reasons FROM exec_intents WHERE order_ref=?",
                      (order_ref,)).fetchone()
        if i is not None:
            out["intent"] = {
                "state": i["state"], "attempts": i["attempts"],
                "reasons": json.loads(i["reasons"]) if i["reasons"] else [],
                "filled": c.execute("SELECT COALESCE(SUM(quantity),0) FROM exec_fills "
                                    "WHERE order_ref=?", (order_ref,)).fetchone()[0],
            }
    if idea_id:
        p = c.execute("SELECT quantity, status, protection, avg_price FROM exec_positions "
                      "WHERE idea_id=?", (idea_id,)).fetchone()
        if p is not None:
            out["position"] = {"quantity": p["quantity"], "status": p["status"],
                               "protection": p["protection"], "avg_price": p["avg_price"]}
        out["open_exceptions"] = sorted(
            r[0] for r in c.execute("SELECT kind FROM exec_exceptions WHERE idea_id=? AND "
                                    "resolved_at IS NULL", (idea_id,)))
    return out


def _release_not_applicable(coord: ExecutionCoordinator, intent: Intent) -> str | None:
    """Why a release does not apply to ``intent`` (None when it does). It applies only, in the
    default exit mode, to a REDUCE / CLOSE that is (a) of unknown outcome after a submission and
    held back (UNKNOWN_OUTCOME_EXIT_NOT_RESENT open for it), or (b) settled NOT_AT_BROKER or
    CANCELLED, not contradicted by the broker since, and not proven ended (it still counts)."""
    if coord.config.exit_validity_seconds is not None:
        return "BOUNDED_MODE"
    if intent.action not in (Action.REDUCE, Action.CLOSE):
        return "NOT_AN_EXIT"
    if intent.state in UNRESOLVED_STATES:
        if intent.attempts == 0:
            return "NEVER_SUBMITTED"
        held_back = any(
            e.kind == UNKNOWN_OUTCOME_EXIT_NOT_RESENT and e.order_ref == intent.order_ref
            for e in coord.store.exceptions(open_only=True))
        return None if held_back else "NOT_HELD_BACK"
    if intent.state != IntentState.CANCELLED \
            or not any(r in SETTLED_WITHOUT_FILL_REASONS for r in intent.reasons):
        return f"STATE_{intent.state.value}"
    if SETTLED_INTENT_CONTRADICTED in intent.reasons:
        return "CONTRADICTED_BY_THE_BROKER"
    if max(intent.quantity - coord.store.filled_quantity(intent.order_ref), 0) <= 0:
        return "NOTHING_UNFILLED"
    coord._refresh_exit_marks()
    if intent.order_ref not in coord._settled_open:
        return "END_PROVEN_BY_THE_BROKER"
    return None


def release_exit_absent(
    coord: ExecutionCoordinator, *, request_id: str, order_ref: str, confirmation: str,
    note: str, operator: str,
) -> OperatorResult:
    """The owner attests that the exit order under ``order_ref`` is absent at the broker for every
    client. The attestation stands in for ONE condition of the settlement rule only, the terminal
    rows: the next normal cycles still need the broker's position in the contract equal to the
    ledger's and corroborated over the window, every working order on the exit side the bot's
    own, and nothing under the ref seen since (``ExecutionCoordinator._prove_settled_exits``);
    then ATTESTED_EXIT_RELEASED once, the exit stops counting as committed and the bot's own
    protective stop is sized or placed for the uncovered quantity only. Nothing else follows from
    it: never a replacement, never any other order. An exit not yet settled is settled
    NOT_AT_BROKER in the same transaction, through the settlement path (its checks included).
    Journaled as OPERATOR_RELEASE_ATTESTED with status APPLIED or REFUSED. Default exit mode
    only. The call reads the broker and writes the store; it sends, amends and cancels nothing."""
    outcome = cat.RELEASE_OUTCOME
    done = _already_done(coord, request_id, cat.RELEASE, order_ref, outcome)
    if done is not None:
        return done
    intent = coord.store.intent(order_ref)
    idea = intent.idea_id if intent else None
    refuse = lambda reasons, before=None: _refuse(
        coord, request_id, cat.RELEASE, reasons, order_ref=order_ref, idea_id=idea,
        before=before, operator=operator, note=note, target=order_ref, outcome=outcome,
        event=OPERATOR_RELEASE_ATTESTED,
    )
    problems = _basic_problems(confirmation, cat.release_phrase(order_ref), note)
    if intent is None:
        return refuse([*problems, "RELEASE_NOT_APPLICABLE:INTENT_UNKNOWN"])
    if coord.config.exit_validity_seconds is not None:
        return refuse([*problems, "RELEASE_NOT_APPLICABLE:BOUNDED_MODE"])
    if coord.release_attestation(order_ref) is not None:
        problems.append("ALREADY_RELEASED" + (":VOID" if coord.release_void(order_ref) else ""))
    else:
        why = _release_not_applicable(coord, intent)
        if why:
            problems.append(f"RELEASE_NOT_APPLICABLE:{why}")
    if problems:
        return refuse(problems)
    before = _state(coord, order_ref, idea)

    # Broker evidence first: everything visible is recorded (fills of every known ref, a
    # contradiction of the settlement); nothing is sent, amended or cancelled by this call.
    if not coord.sync(record_only=True):
        return refuse(["BROKER_UNREADABLE"], before)
    try:
        open_orders = coord.broker.open_orders()
        executions = coord.broker.executions()
        completed = coord.broker.completed_orders()
        broker_positions = coord.broker.positions()
    except BrokerError:
        coord.mark_broker_unreadable("operator release", BrokerError("read failed"))
        return refuse(["BROKER_UNREADABLE"], before)
    refs = {r.order_ref for r in coord.store.orders(order_ref)} | {order_ref}
    shown = sorted({f"WORKING:{o.order_ref}" for o in open_orders if o.order_ref in refs}
                   | {f"EXECUTION:{f.exec_id}" for f in executions if f.order_ref in refs}
                   | {f"COMPLETED:{o.order_ref}:{o.status.value}" for o in completed
                      if o.order_ref in refs})
    if shown:
        # Visible: the broker's evidence decides it (adopted, or a contradiction of the
        # settlement); there is nothing to attest.
        return refuse([f"BROKER_SHOWS_ORDER:{','.join(shown)}"], before)
    intent = coord.store.intent(order_ref)
    why = _release_not_applicable(coord, intent)
    if why:
        return refuse([f"RELEASE_NOT_APPLICABLE:{why}"], before)
    settle_now = intent.state in UNRESOLVED_STATES
    applied = coord.store.filled_quantity(order_ref)
    if settle_now:
        if applied:
            # Fills of it were applied: it reached the broker, so it cannot be declared absent
            # (settle it CANCELLED once the broker shows how it ended).
            return refuse([f"RELEASE_NOT_APPLICABLE:LEDGER_HAS_FILLS_OF_THIS_ORDER:{applied}"],
                          before)
        contradiction = _position_contradiction(coord, intent, 0, broker_positions,
                                                 "NOT_AT_BROKER")
        if contradiction:
            return refuse([contradiction], before)
    now = coord.clock()
    unfilled = max(intent.quantity - applied, 0)
    try:
        after = _apply_release(coord, intent, settle_now, request_id, operator, note, before,
                               unfilled, applied, now)
    except _ReleaseConflict as exc:
        return refuse([str(exc)], before)
    return OperatorResult(status="APPLIED", before=before, after=after)


class _ReleaseConflict(Exception):
    """Read again under the write lock, the release no longer applies (another request released
    or settled the exit meanwhile): nothing of this request is applied."""


def _apply_release(coord, intent, settle_now, request_id, operator, note, before, unfilled,
                   applied, now) -> dict:
    """One transaction under the write lock (``tx_immediate``): the checks that another request
    could have changed are read again inside it (no attestation of the exit yet; the intent in
    the state the call checked), then the settlement it makes (an exit not yet settled) and the
    OPERATOR_RELEASE_ATTESTED row."""
    ref, idea = intent.order_ref, intent.idea_id
    with coord.store.tx_immediate() as c:
        earlier = c.execute(
            "SELECT 1 FROM exec_journal WHERE order_ref=? AND event=? AND "
            "json_extract(detail, '$.status')='APPLIED'",
            (ref, OPERATOR_RELEASE_ATTESTED)).fetchone()
        if earlier is not None:
            raise _ReleaseConflict("ALREADY_RELEASED")
        state = c.execute("SELECT state FROM exec_intents WHERE order_ref=?",
                          (ref,)).fetchone()["state"]
        if state != intent.state.value:
            raise _ReleaseConflict(f"RELEASE_NOT_APPLICABLE:STATE_{state}")
        if settle_now:
            _apply_settlement(coord, intent, coord.store.orders(ref), "NOT_AT_BROKER", 0, None,
                              request_id, operator, note, before, c=c, part_of=cat.RELEASE)
        after = _state_c(c, ref, idea)
        coord.store.log(
            now, OPERATOR_RELEASE_ATTESTED, order_ref=ref, idea_id=idea, c=c,
            request_id=request_id, action=cat.RELEASE, target=ref, outcome=cat.RELEASE_OUTCOME,
            status="APPLIED", settled_now=settle_now, unfilled=unfilled, filled=applied,
            attempts=intent.attempts, before=before, after=after, operator=operator, note=note,
            note_sha256=note_digest(note),
            rule=("the owner attests the order absent at the broker for every client: it stands "
                  "in for the terminal records only; the position, the window and the exit-side "
                  "orders are still required, and it never triggers any order but the bot's own "
                  "protective stop"),
        )
    return after


def attribute_executions(
    coord: ExecutionCoordinator, *, request_id: str, idea_id: str, executions: dict[str, int],
    confirmation: str, note: str, operator: str,
) -> OperatorResult:
    """After a manual exit, the owner allocates the broker's own executions to ``idea_id``:
    ``executions`` maps each execution id to THIS idea's TOTAL allocation of it (the owner's
    decision 62, point 4: one execution may be split between ideas in the same account and
    contract, each on its exit side). An allocation (execution, idea) exists at most once and is
    never amended: a second request naming the same pair, with any quantity and any request id,
    changes nothing and is refused EXECUTION_ALREADY_APPLIED. Each execution must be in the
    broker's executions now, in the idea's contract, on its exit side, and not an execution of
    one of the bot's own orders. The caps (the sum of all allocations of an execution within its
    quantity; the idea's allocations within what it holds; the ledger never moved further from,
    or past, the broker's position in the contract) are checked, then checked again inside the
    one transaction (``tx_immediate``, the store's write lock) that writes, per execution, the
    ledger fill at the broker's own price and time, the allocation row and its
    OPERATOR_EXECUTION_ATTRIBUTED row (status APPLIED; a refusal is one such row with status
    REFUSED). Inside it the store's side of each cap is read again (the pair, the execution's
    allocations, the idea's holding, and the contract's ledger for the position cap); the
    broker's position is the one this call read before it (the transaction makes no broker
    call). The next normal cycle reconciles protection (the stop cancelled when the idea is
    flat, sized to what is held when part is left). Default exit mode only. It sends, amends and
    cancels nothing."""
    outcome = cat.executions_text(executions) if isinstance(executions, dict) else str(executions)
    done = _already_done(coord, request_id, cat.ATTRIBUTE, idea_id, outcome)
    if done is not None:
        return done
    refuse = lambda reasons, before=None: _refuse(
        coord, request_id, cat.ATTRIBUTE, reasons, idea_id=idea_id, before=before,
        operator=operator, note=note, target=idea_id, outcome=outcome,
        event=OPERATOR_EXECUTION_ATTRIBUTED,
    )
    if not isinstance(executions, dict):
        return refuse(["EXECUTIONS_REQUIRED"])
    problems = _basic_problems(confirmation, cat.attribute_phrase(idea_id, executions), note)
    if not executions:
        problems.append("EXECUTIONS_REQUIRED")
    for exec_id, qty in sorted(executions.items()):
        if not isinstance(exec_id, str) or cat.execution_id_problem(exec_id):
            problems.append(f"EXECUTION_ID_MALFORMED:{exec_id!r}")
        if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
            problems.append(f"EXECUTION_QUANTITY_INVALID:{exec_id}")
    pos = coord.store.position(idea_id)
    if pos is None:
        return refuse([*problems, "IDEA_UNKNOWN"])
    if coord.config.exit_validity_seconds is not None \
            and not coord.config.attribution_in_bounded_mode:
        # The owner's decision 62, point 5: both releases are default-mode only. DECIDED 94: the
        # attribution is admitted in the bounded mode where the switch says so (paper-portfolio-1).
        return refuse([*problems, "RELEASE_NOT_APPLICABLE:BOUNDED_MODE"])
    if problems:
        return refuse(problems)
    before = _state(coord, None, idea_id)
    if not coord.sync(record_only=True):
        return refuse(["BROKER_UNREADABLE"], before)
    try:
        fills = coord.broker.executions()
        broker_positions = coord.broker.positions()
    except BrokerError:
        coord.mark_broker_unreadable("operator attribution", BrokerError("read failed"))
        return refuse(["BROKER_UNREADABLE"], before)
    pos = coord.store.position(idea_id)
    key = coord._key_of(pos.symbol, pos.asset_class, pos.contract_key)
    long = pos.position_side == PositionSide.LONG
    exit_side = OrderSide.SELL if long else OrderSide.BUY
    by_id = {f.exec_id: f for f in fills}
    known = {r.order_ref for r in coord.store.orders()} \
        | {i.order_ref for i in coord.store.intents()}
    for exec_id, qty in sorted(executions.items()):
        f = by_id.get(exec_id)
        if f is None:
            problems.append(f"EXECUTION_NOT_AT_BROKER:{exec_id}")
            continue
        if f.order_ref in known or f.order_ref.startswith("TB-") \
                or coord.store.has_fill(exec_id):
            # One of the bot's own orders (or one under the bot's prefix this store does not
            # know): the normal path applies its fills, never an operator.
            problems.append(f"EXECUTION_IS_THE_BOTS_OWN:{exec_id}:{f.order_ref}")
            continue
        if f.contract.contract_key != key or f.side != exit_side:
            problems.append(f"EXECUTION_WRONG_CONTRACT_OR_SIDE:{exec_id}:"
                            f"{f.contract.contract_key}:{f.side.value}")
            continue
        problem = _allocation_problem(coord, exec_id, idea_id, qty, f.quantity)
        if problem:
            problems.append(problem)
    total = sum(executions.values())
    if total > pos.quantity:
        problems.append(f"ATTRIBUTION_EXCEEDS_IDEA_POSITION:{total}>{pos.quantity}")
    sign = 1 if long else -1
    ledger = sum((1 if p.position_side == PositionSide.LONG else -1) * p.quantity
                 for p in _ideas_in(coord, key) if p.quantity > 0)
    broker = sum(p.quantity for p in broker_positions if p.contract.contract_key == key)
    moved = ledger - sign * total
    if sign * (moved - broker) < 0:
        # The ledger would end beyond the broker's position (or it already is): further from it.
        problems.append(f"ATTRIBUTION_NOT_SUPPORTED_BY_POSITION:ledger={ledger},"
                        f"after={moved},broker={broker}")
    if problems:
        return refuse(problems, before)
    coord.store.ensure_attributions()
    now = coord.clock()
    try:
        after = _apply_attribution(coord, request_id, idea_id, executions, by_id, pos, key,
                                   exit_side, outcome, total, ledger, moved, broker, before,
                                   operator, note, now,
                                   members=frozenset(p.idea_id for p in _ideas_in(coord, key)))
    except _AttributionConflict as exc:
        return refuse([str(exc)], before)
    # The owner's decision 62, point 3: flat while an exit of it of unknown outcome may still
    # execute, the idea keeps that order's blocking record open from this moment (records only).
    coord.flat_but_exposed(idea_id)
    return OperatorResult(status="APPLIED", before=before, after=after)


def _allocation_problem(coord, exec_id: str, idea_id: str, qty: int, exec_qty: int,
                        c=None) -> str | None:
    """The allocation rule (the owner's decision 62, point 4): the pair (execution, idea) not
    allocated yet, and the sum of the execution's allocations, this one included, within the
    broker's fill. ``c``: read inside the applying transaction."""
    have = coord.store.allocation(exec_id, idea_id, c)
    if have is not None:
        return f"EXECUTION_ALREADY_APPLIED:{exec_id}:allocated_to_this_idea={have}"
    already = coord.store.attributed_quantity(exec_id, c)
    if already + qty > exec_qty:
        return f"EXECUTION_ALREADY_APPLIED:{exec_id}:{already}+{qty}>{exec_qty}"
    return None


class _AttributionConflict(Exception):
    """A cap read again inside the applying transaction leaves no room (another request applied
    an allocation meanwhile): nothing of this request is applied."""


def _apply_attribution(coord, request_id, idea_id, executions, by_id, pos, key, exit_side,
                       outcome, total, ledger, moved, broker, before, operator, note,
                       now, *, members: frozenset[str] = frozenset()) -> dict:
    """One transaction under the store's write lock (``tx_immediate``: BEGIN IMMEDIATE takes
    SQLite's RESERVED lock before the caps are read, so a second writer waits until this one has
    committed and then reads its allocations and its ledger): the caps read again (the pair, the
    execution's sum, the idea's holding, and the position cap from the contract's ledger read
    now against the broker's position the call read: review round 5, section 3), then per
    execution the fill (``apply_fill``), its allocation row (UNIQUE per pair) and its
    OPERATOR_EXECUTION_ATTRIBUTED row. ``members``: the ideas the call found in the contract (a
    row written before round 2 has no contract key of its own). A crash anywhere inside leaves
    nothing of it."""
    with coord.store.tx_immediate() as c:
        held = c.execute("SELECT quantity FROM exec_positions WHERE idea_id=?",
                         (idea_id,)).fetchone()["quantity"]
        if total > held:
            raise _AttributionConflict(f"ATTRIBUTION_EXCEEDS_IDEA_POSITION:{total}>{held}")
        for exec_id, qty in sorted(executions.items()):
            problem = _allocation_problem(coord, exec_id, idea_id, qty, by_id[exec_id].quantity,
                                          c)
            if problem:
                raise _AttributionConflict(problem)
        # The position cap, read again: another request may have moved the contract's ledger
        # since this call checked it (two requests that each pass alone could together move the
        # ledger past the broker's position).
        sign = 1 if exit_side == OrderSide.SELL else -1
        ledger = sum(
            (1 if r["position_side"] == PositionSide.LONG.value else -1) * r["quantity"]
            for r in c.execute("SELECT idea_id, quantity, position_side, contract_key "
                               "FROM exec_positions").fetchall()
            if r["quantity"] > 0 and (r["contract_key"] == key or r["idea_id"] in members))
        moved = ledger - sign * total
        if sign * (moved - broker) < 0:
            raise _AttributionConflict(f"ATTRIBUTION_NOT_SUPPORTED_BY_POSITION:ledger={ledger},"
                                       f"after={moved},broker={broker}")
        applied = []
        for exec_id, qty in sorted(executions.items()):
            f = by_id[exec_id]
            fill_id = f"ATTRIBUTED:{exec_id}:{idea_id}"
            row = OrderRow(
                order_ref=f"ATTRIBUTED:{exec_id}", intent_ref=f"ATTRIBUTED:{exec_id}",
                idea_id=idea_id, role=Role.EXIT, symbol=pos.symbol, side=exit_side.value,
                quantity=qty, order_type="MANUAL", status=OrderStatus.FILLED.value,
                updated_at=now, contract_key=key,
            )
            after_pos = coord.store.apply_fill(
                exec_id=fill_id, order=row, quantity=qty, price=f.price,
                executed_at=f.executed_at, at=now, c=c,
            )
            coord.store.record_attribution(
                c, fill_exec_id=fill_id, broker_exec_id=exec_id, request_id=request_id,
                idea_id=idea_id, quantity=qty, price=f.price, executed_at=f.executed_at, at=now)
            applied.append((exec_id, qty, f, fill_id,
                            after_pos.quantity if after_pos is not None else None))
        after = _state_c(c, None, idea_id)
        for exec_id, qty, f, fill_id, ledger_quantity in applied:
            coord.store.log(
                now, OPERATOR_EXECUTION_ATTRIBUTED, order_ref=None, idea_id=idea_id, c=c,
                request_id=request_id, action=cat.ATTRIBUTE, target=idea_id, outcome=outcome,
                status="APPLIED", exec_id=exec_id, quantity=qty, price=str(f.price),
                executed_at=f.executed_at.isoformat(), broker_order_id=f.broker_order_id,
                broker_order_ref=f.order_ref, execution_quantity=f.quantity,
                fill_exec_id=fill_id, ledger_quantity=ledger_quantity,
                executions=dict(sorted(executions.items())), total=total, ledger_before=ledger,
                ledger_after=moved, broker=broker, before=before, after=after,
                operator=operator, note=note, note_sha256=note_digest(note),
                rule=("the broker's own execution of a manual exit, allocated by the owner to "
                      "this idea: applied once, at the broker's price and time; protection is "
                      "reconciled by the next normal cycle"),
            )
    return after


# ============================================================================ verification


def _blocking_in(coord, report, key: str, exclude=None) -> list[str]:
    """Blocking discrepancy kinds in the contract (``exclude``: the exception being cleared, whose
    own reconciliation line is not evidence against clearing it)."""
    ideas = {p.idea_id for p in _ideas_in(coord, key)}
    symbol = next((p.symbol for p in _ideas_in(coord, key)), None)
    out = []
    for d in report.blocking:
        if exclude is not None and d.kind.value == exclude.kind \
                and d.order_ref == exclude.order_ref and d.idea_id == exclude.idea_id:
            continue
        if (
            d.contract_key == key
            or (d.idea_id is not None and d.idea_id in ideas)
            or (d.contract_key is None and d.symbol is not None and d.symbol == symbol)
        ):
            out.append(d.kind.value)
    return sorted(set(out))


def _no_fill_settlement(coord, e) -> tuple[Intent | None, object]:
    """The intent and settlement journal entry of a NOT_AT_BROKER or CANCELLED settlement."""
    intent = coord.store.intent(e.order_ref) if e.order_ref else None
    if intent is None or not any(r in SETTLED_WITHOUT_FILL_REASONS for r in intent.reasons):
        return None, None
    return intent, coord.settlement_record(intent.order_ref)


def _no_trace_run(coord, intent, record, now) -> tuple[float, list]:
    """Seconds since the settlement and the consecutive no-trace lookups after it (a failed
    lookup breaks the run)."""
    since = (now - record.at).total_seconds()
    run = []
    for j in coord.store.journal(intent.order_ref):
        if j.seq <= record.seq:
            continue
        if j.event == "SETTLEMENT_LOOKUP_FAILED":
            run = []
        elif j.event == "SETTLEMENT_NO_TRACE_LOOKUP" and j.at > record.at:
            run.append(j.at)
    return since, run


def _no_trace_run_complete(coord, intent, record, now) -> bool:
    """The run after the settlement already satisfies the evidence rule (settle period, at least
    ``exit_no_trace_lookups`` no-trace lookups spread over it): another row would change
    nothing."""
    since, run = _no_trace_run(coord, intent, record, now)
    cfg = coord.config
    span = (run[-1] - run[0]).total_seconds() if run else 0.0
    return since >= cfg.settle_seconds and len(run) >= cfg.exit_no_trace_lookups \
        and span >= cfg.settle_seconds


def _last_run_row(coord, intent, record) -> str | None:
    """The last lookup row (no trace, or failed) journaled for ``intent`` after its settlement."""
    last = None
    for j in coord.store.journal(intent.order_ref):
        if j.seq > record.seq and j.event in ("SETTLEMENT_NO_TRACE_LOOKUP",
                                              "SETTLEMENT_LOOKUP_FAILED"):
            last = j.event
    return last


def _settled_exit_still_counts(coord: ExecutionCoordinator, intent: Intent) -> bool:
    """A REDUCE / CLOSE settled NOT_AT_BROKER or CANCELLED whose end the broker has not proven and
    that no release has ended: it still counts as committed (``ExecutionCoordinator._settled_open``,
    default exit mode only; always False in the bounded mode)."""
    if intent.action not in (Action.REDUCE, Action.CLOSE):
        return False
    coord._refresh_exit_marks()
    return intent.order_ref in coord._settled_open \
        and not coord.release_taken_effect(intent.order_ref)


def lift_verified_blocks(coord: ExecutionCoordinator) -> list[int]:
    """Resolve each open OPERATOR_SETTLEMENT_UNVERIFIED whose contract a full successful sync and a
    reconciliation made now show without blocking discrepancy. A NOT_AT_BROKER or CANCELLED
    settlement first needs, after it, the settle period and ``exit_no_trace_lookups`` consecutive
    no-trace lookups spread over at least that period (each call is one lookup). Returns the ids
    resolved."""
    pending = [
        e for e in coord.store.exceptions(open_only=True)
        if e.kind == OPERATOR_SETTLEMENT_UNVERIFIED
    ]
    if not pending:
        return []
    no_fill = {e.id: _no_fill_settlement(coord, e) for e in pending}
    no_fill = {k: v for k, v in no_fill.items() if v[0] is not None and v[1] is not None}
    synced = coord.sync()
    reads = None
    if synced and no_fill:
        try:
            since = min(r.at for _, r in no_fill.values()) - COMPLETED_LOOKBACK
            reads = (coord.broker.open_orders(), coord.broker.executions(),
                     coord.broker.completed_orders(since=since))
        except BrokerError as exc:
            coord.mark_broker_unreadable("settlement lookup", exc)
    now = coord.clock()
    # The owner's decision 6 of DECIDED 61 (default exit mode; the bounded mode is unchanged):
    # one row per change of result, not one per cycle. A run that is already complete (the
    # settle period and enough spread lookups after the settlement) gains nothing from another
    # no-trace row, and a lookup that fails again after a failure changes nothing either.
    once = coord.config.exit_validity_seconds is None
    for intent, record in no_fill.values():
        if reads is None:
            if once and _last_run_row(coord, intent, record) == "SETTLEMENT_LOOKUP_FAILED":
                continue
            coord.store.log(now, "SETTLEMENT_LOOKUP_FAILED", order_ref=intent.order_ref,
                            idea_id=intent.idea_id, rule="a failed lookup restarts the run")
            continue
        fresh = coord.store.intent(intent.order_ref)
        if fresh is None or fresh.state != intent.state or fresh.reasons != intent.reasons:
            continue  # contradicted by the sync just made
        trace = coord.settlement_trace(fresh, *reads)
        if trace:  # seen between the sync and this read: the next sync raises the contradiction
            continue
        if once and _no_trace_run_complete(coord, intent, record, now):
            continue
        coord.store.log(now, "SETTLEMENT_NO_TRACE_LOOKUP", order_ref=intent.order_ref,
                        idea_id=intent.idea_id,
                        rule="no trace in open orders, executions or completed orders")
    if not synced or (reads is None and no_fill):
        return []
    report = coord.reconcile()
    if any(d.kind == DiscrepancyKind.BROKER_UNREADABLE for d in report.discrepancies):
        return []
    lifted = []
    for e in pending:
        if coord.store.exception(e.id).resolved_at is not None:
            continue  # superseded by a contradiction during the sync
        intent = coord.store.intent(e.order_ref) if e.order_ref else None
        if intent is None:
            continue
        declared = coord.store.declared_fill(intent.order_ref)
        if declared is not None and declared["declared_state"] == "PARTIAL":
            continue  # part of the declared fill is not evidenced yet (review F10)
        if e.id in no_fill:
            record = no_fill[e.id][1]
            since, run = _no_trace_run(coord, intent, record, now)
            cfg = coord.config
            span = (run[-1] - run[0]).total_seconds() if run else 0.0
            if since < cfg.settle_seconds or len(run) < cfg.exit_no_trace_lookups \
                    or span < cfg.settle_seconds:
                continue
            if _settled_exit_still_counts(coord, intent):
                # Default exit mode (the owner's decision 61, point 3): an exit settled without a
                # fill keeps its block while it may still work, also once the idea is flat (a
                # fill of it would open the other side): until the broker's own records prove
                # its end, or the owner's release takes effect.
                continue
        key = _contract_key(coord, intent)
        blocking = _blocking_in(coord, report, key)
        if blocking:
            continue
        now = coord.clock()
        with coord.store.tx() as c:
            if coord.store.resolve_exception_id(e.id, now, c):
                coord.store.log(
                    now, "OPERATOR_SETTLEMENT_VERIFIED", order_ref=e.order_ref,
                    idea_id=e.idea_id, c=c, exception_id=e.id, contract=key,
                    reconciliation_at=report.checked_at.isoformat(),
                    rule="full sync and reconciliation after the settlement: contract clean",
                )
                lifted.append(e.id)
    return lifted


# ============================================================================ clear / acknowledge


def clear_exception(
    coord: ExecutionCoordinator, *, request_id: str, exc_id: int, kind: str, confirmation: str,
    note: str, operator: str,
) -> OperatorResult:
    """Close a CLEAR-class exception (LEDGER_REVERSAL) only when a full sync and reconciliation
    made now show its contract without blocking discrepancy."""
    done = _already_done(coord, request_id, cat.CLEAR, str(exc_id), kind)
    if done is not None:
        return done
    e = coord.store.exception(exc_id)
    idea = e.idea_id if e else None
    ref = e.order_ref if e else None
    refuse = lambda reasons: _refuse(
        coord, request_id, cat.CLEAR, reasons, order_ref=ref, idea_id=idea, operator=operator,
        note=note, target=str(exc_id), outcome=kind,
    )
    problems = _basic_problems(confirmation, cat.clear_phrase(exc_id, kind), note)
    if e is None:
        return refuse([*problems, "EXCEPTION_UNKNOWN"])
    if e.kind != kind:
        problems.append(f"KIND_MISMATCH:{e.kind}")
    if e.resolved_at is not None:
        problems.append("EXCEPTION_ALREADY_RESOLVED")
    if cat.action_for(e.kind)[0] != cat.CLEAR:
        problems.append(f"NOT_OPERATOR_CLEARABLE:{cat.action_for(e.kind)[0]}")
    if problems:
        return refuse(problems)
    before = _state(coord, ref, idea)
    if not coord.sync():
        return refuse(["BROKER_UNREADABLE"])
    report = coord.reconcile()
    if any(d.kind == DiscrepancyKind.BROKER_UNREADABLE for d in report.discrepancies):
        return refuse(["BROKER_UNREADABLE"])
    pos = coord.store.position(idea) if idea else None
    key = (
        coord._key_of(pos.symbol, pos.asset_class, pos.contract_key) if pos else f"IDEA:{idea}"
    )
    blocking = _blocking_in(coord, report, key, exclude=e)
    earlier = e.kind == DECLARED_FILL_FROM_EARLIER_VERSION
    if earlier:
        # The executions held for the earlier version's row are the record's own lines: the
        # contract must reconcile clean as it stands apart from them (correction 1, item 4).
        held = [d for d in report.blocking if d.kind == DiscrepancyKind.UNAPPLIED_EXECUTION
                and d.order_ref == ref]
        blocking = _blocking_in(coord, report.model_copy(update={"discrepancies": [
            d for d in report.discrepancies if d not in held]}), key, exclude=e)
    reasons = [f"CONTRACT_NOT_CLEAN:{','.join(blocking)}"] if blocking else []
    if e.kind == SETTLED_INTENT_CONTRADICTED and ref:
        # Review N4: the order that contradicted the settlement must have ended at the broker.
        try:
            problem = _contradicting_order_problem(coord, ref)
        except BrokerError:
            return refuse(["BROKER_UNREADABLE"])
        if problem:
            reasons.insert(0, problem)
    row, waiting = None, 0
    if earlier and not reasons:
        row = coord.store.declared_fill(ref)
        if row is None or row["declared_rule"] is not None \
                or row["declared_state"] not in ("DECLARED", "PARTIAL"):
            return refuse(["DECLARATION_NOT_FROM_AN_EARLIER_VERSION"])
        try:
            waiting = sum(f.quantity for f in coord.broker.executions()
                          if f.order_ref == ref and not coord.store.has_fill(f.exec_id))
        except BrokerError:
            return refuse(["BROKER_UNREADABLE"])
    if reasons:
        return refuse(reasons)
    now = coord.clock()
    with coord.store.tx() as c:
        coord.store.resolve_exception_id(exc_id, now, c)
        if row is not None:
            counted, total = coord.store.adopt_earlier_declaration(row["exec_id"], waiting, now, c)
            coord.store.log(
                now, EARLIER_DECLARATION_REBASED, order_ref=ref, idea_id=idea, c=c,
                request_id=request_id, exec_id=row["exec_id"], counted_before=row["quantity"],
                declared_before=row["declared_quantity"], still_counted=counted,
                declared_quantity=total, waiting=waiting,
                rule="cleared on a clean reconciliation: the ledger is kept as it stands and the "
                "earlier version's declaration re-based so that the executions held for it "
                "replace it and move nothing")
        coord.store.log(
            now, "OPERATOR_CLEARED", order_ref=ref, idea_id=idea, c=c, request_id=request_id,
            action=cat.CLEAR, target=str(exc_id), outcome=kind, status="APPLIED",
            exception_id=exc_id, kind=e.kind, before=before,
            after=_state_after_resolve(before, e.kind), contract=key, operator=operator,
            note=note, note_sha256=note_digest(note),
            rule="cleared only after a full sync and reconciliation show the contract clean",
        )
    return OperatorResult(status="APPLIED", before=before, after=_state(coord, ref, idea))


def _contradicting_order_problem(coord: ExecutionCoordinator, ref: str) -> str | None:
    """Review N4: the reason the order that contradicted a settlement has not ended at the broker
    (None when it has): still in the working orders, or no terminal completed-orders row for it.
    Raises BrokerError when the broker cannot be read."""
    working = next((o for o in coord.broker.open_orders() if o.order_ref == ref), None)
    if working is not None:
        return f"CONTRADICTING_ORDER_NOT_TERMINAL:{ref}:{working.status.value}"
    intent = coord.store.intent(ref)
    since = intent.created_at - COMPLETED_LOOKBACK if intent is not None else None
    done = [o for o in coord.broker.completed_orders(since=since) if o.order_ref == ref]
    if not any(o.status in TERMINAL_STATUSES for o in done):
        return f"CONTRADICTING_ORDER_NOT_TERMINAL:{ref}:NO_TERMINAL_STATE_AT_BROKER"
    return None


def acknowledge_exception(
    coord: ExecutionCoordinator, *, request_id: str, exc_id: int, kind: str, confirmation: str,
    note: str, operator: str,
) -> OperatorResult:
    """Close an ACKNOWLEDGE-class record (it blocks no exposure); no broker read is needed."""
    done = _already_done(coord, request_id, cat.ACKNOWLEDGE, str(exc_id), kind)
    if done is not None:
        return done
    e = coord.store.exception(exc_id)
    idea = e.idea_id if e else None
    ref = e.order_ref if e else None
    problems = _basic_problems(confirmation, cat.acknowledge_phrase(exc_id, kind), note)
    if e is None:
        problems.append("EXCEPTION_UNKNOWN")
    else:
        if e.kind != kind:
            problems.append(f"KIND_MISMATCH:{e.kind}")
        if e.resolved_at is not None:
            problems.append("EXCEPTION_ALREADY_RESOLVED")
        if cat.action_for(e.kind)[0] != cat.ACKNOWLEDGE:
            problems.append(f"NOT_ACKNOWLEDGEABLE:{cat.action_for(e.kind)[0]}")
    if problems:
        return _refuse(coord, request_id, cat.ACKNOWLEDGE, problems, order_ref=ref, idea_id=idea,
                       operator=operator, note=note, target=str(exc_id), outcome=kind)
    before = _state(coord, ref, idea)
    now = coord.clock()
    with coord.store.tx() as c:
        coord.store.resolve_exception_id(exc_id, now, c)
        coord.store.log(
            now, "OPERATOR_ACKNOWLEDGED", order_ref=ref, idea_id=idea, c=c,
            request_id=request_id, action=cat.ACKNOWLEDGE, target=str(exc_id), outcome=kind,
            status="APPLIED", exception_id=exc_id,
            kind=e.kind, before=before, after=_state_after_resolve(before, e.kind),
            operator=operator, note=note, note_sha256=note_digest(note),
        )
    return OperatorResult(status="APPLIED", before=before, after=_state(coord, ref, idea))


def _state_after_resolve(before: dict, kind: str) -> dict:
    after = json.loads(json.dumps(before))
    kinds = list(after.get("open_exceptions", []))
    if kind in kinds:
        kinds.remove(kind)
    after["open_exceptions"] = kinds
    return after

