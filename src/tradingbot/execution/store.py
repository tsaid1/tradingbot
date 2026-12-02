"""Durable execution state: intents (write-ahead), our view of each broker order, applied fills, the
follower ledger, an append-only journal and exception records. SQLite, one file, like the rest of
the repo.

The follower ledger changes only when a broker fill is applied (``apply_fill``); nothing here
infers a position from an order having been sent.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path

from pydantic import Field

from tradingbot.models import Action, AssetClass, PositionSide, StrictModel

SCHEMA = """
CREATE TABLE IF NOT EXISTS exec_intents (
    order_ref TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    action_id TEXT NOT NULL,
    action TEXT NOT NULL,
    idea_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT,
    quantity INTEGER NOT NULL,
    order_type TEXT,
    limit_price TEXT,
    stop_price TEXT,
    target_price TEXT,
    gate_status TEXT NOT NULL,
    gate_reasons TEXT NOT NULL,
    account TEXT NOT NULL,
    state TEXT NOT NULL,
    broker_status TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    reasons TEXT NOT NULL DEFAULT '[]',
    source_published_at TEXT,
    entry_reference TEXT,
    submitted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (source_id, revision, action_id)
);
CREATE TABLE IF NOT EXISTS exec_orders (
    order_ref TEXT PRIMARY KEY,
    intent_ref TEXT NOT NULL REFERENCES exec_intents(order_ref),
    idea_id TEXT NOT NULL,
    role TEXT NOT NULL,
    parent_ref TEXT,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    order_type TEXT NOT NULL,
    limit_price TEXT,
    stop_price TEXT,
    status TEXT NOT NULL,
    filled_quantity INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS exec_fills (
    exec_id TEXT PRIMARY KEY,
    order_ref TEXT NOT NULL,
    idea_id TEXT NOT NULL,
    role TEXT NOT NULL,
    side TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    price TEXT NOT NULL,
    executed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS exec_positions (
    idea_id TEXT PRIMARY KEY,
    symbol TEXT NOT NULL,
    asset_class TEXT NOT NULL,
    position_side TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity >= 0),
    avg_price TEXT,
    stop_price TEXT,
    target_price TEXT,
    stop_ref TEXT,
    target_ref TEXT,
    status TEXT NOT NULL,
    protection TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS exec_journal (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    order_ref TEXT,
    idea_id TEXT,
    event TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS exec_exceptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    idea_id TEXT,
    order_ref TEXT,
    detail TEXT NOT NULL,
    resolved_at TEXT
);
"""


class IntentState(str, Enum):
    RECORDED = "RECORDED"  # durably written, submission outcome not yet known
    UNRESOLVED = "UNRESOLVED"  # ack lost or lookup failed: look up, never resend blindly
    WORKING = "WORKING"  # acknowledged; working or partially filled
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"  # terminal; may carry a partial fill
    REJECTED = "REJECTED"
    APPLIED = "APPLIED"  # a MODIFY confirmed at the broker
    HALTED = "HALTED"  # the halt switch was present; nothing submitted
    REFUSED = "REFUSED"  # an execution precondition failed; nothing submitted


UNRESOLVED_STATES = frozenset({IntentState.RECORDED, IntentState.UNRESOLVED})
# An exit fill larger than the follower position: the broker account went through flat.
LEDGER_REVERSAL = "LEDGER_REVERSAL"
# The states of a declared fill (review F10) that still count some of it: DECLARED (no broker
# execution of its order yet), PARTIAL (the executions cover part of it, the rest still counts),
# KEPT (the order is over with fewer executions than declared and the broker's confirmed position
# agrees with the declaration: the rest still counts, decided once). REPLACED: nothing counts.
DECLARED_COUNTING_STATES = ("DECLARED", "PARTIAL", "KEPT")
# The mark (``exec_fills.declared_rule``) on every declared fill this version writes or re-bases:
# its ``declared_quantity`` is the operator's TOTAL for the order and each broker execution of the
# order replaces it as it is applied (``apply_fill``). A declared row without it was written by an
# earlier version (which kept the declared PART and applied the executions on top): while it is
# not finished it is never processed (``ExecutionCoordinator._earlier_declarations``).
DECLARED_RULE = "ORDER_TOTAL"


class Role(str, Enum):
    ENTRY = "ENTRY"  # opens or adds
    EXIT = "EXIT"  # reduce-only REDUCE / CLOSE
    STOP = "STOP"  # protective stop child
    TARGET = "TARGET"  # protective target child
    # A stop in the execution instrument beside a reference-triggered stop (multi-asset mapping):
    # it protects the hours the reference series does not update.
    BACKSTOP = "BACKSTOP"


PROTECTIVE_ROLES = frozenset({Role.STOP, Role.TARGET, Role.BACKSTOP})


class Intent(StrictModel):
    order_ref: str
    source_id: str
    revision: int
    action_id: str
    action: Action
    idea_id: str
    symbol: str
    side: str | None = None
    quantity: int = Field(ge=0)
    order_type: str | None = None
    limit_price: str | None = None
    stop_price: str | None = None
    target_price: str | None = None
    gate_status: str
    gate_reasons: list[str] = Field(default_factory=list)
    account: str
    state: IntentState
    broker_status: str | None = None
    attempts: int = 0
    reasons: list[str] = Field(default_factory=list)
    # When the source post was published: a resend after an unknown outcome re-checks freshness.
    source_published_at: datetime | None = None
    # The source's entry level (OPEN / ADD), so a resend can re-run the entry checks around it.
    entry_reference: str | None = None
    # When the last submission request was made: the no-trace settle period counts from here.
    submitted_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    # The resolved contract (ContractRef JSON) and its identity; None on a refusal before resolve
    # and on intents recorded before round 2.
    contract_key: str | None = None
    contract: str | None = None
    # The gateway's execution plan for an action in a mapped family (models.ExecutionPlan JSON).
    plan: str | None = None


class OrderRow(StrictModel):
    order_ref: str
    intent_ref: str
    idea_id: str
    role: Role
    parent_ref: str | None = None
    symbol: str
    side: str
    quantity: int
    order_type: str
    limit_price: str | None = None
    stop_price: str | None = None
    status: str
    filled_quantity: int = 0
    updated_at: datetime
    contract_key: str | None = None
    # A broker-side price condition on a reference series (broker.PriceCondition JSON).
    condition: str | None = None


class LedgerPosition(StrictModel):
    """One follower idea. ``status``: PENDING (entry working, nothing filled yet), OPEN, CLOSED,
    NOT_FILLED (the entry ended without any fill), REVERSED (an exit fill exceeded the position:
    the ledger stops at zero and a LEDGER_REVERSAL exception holds the excess)."""

    idea_id: str
    symbol: str
    asset_class: AssetClass
    position_side: PositionSide
    quantity: int = Field(ge=0)
    avg_price: str | None = None
    stop_price: str | None = None
    target_price: str | None = None
    stop_ref: str | None = None
    target_ref: str | None = None
    status: str
    # CONFIRMED only after a successful broker check made after the last applied fill; every
    # applied fill resets it to UNKNOWN (safety review M1). UNPROTECTED when the check saw no cover.
    protection: str | None = None
    updated_at: datetime
    # The idea's contract (ContractRef JSON) and identity: positions, caps, netting and
    # reconciliation key on this, never on the symbol alone.
    contract_key: str | None = None
    contract: str | None = None
    # Multi-asset mapping. EXECUTION: stop and target are execution prices (as before). REFERENCE:
    # they are reference-series levels held as broker-side conditions on ``reference_key``; a
    # ``backstop_ref`` stop at ``backstop_price`` (execution prices) may work beside them.
    protection_series: str | None = None
    reference_key: str | None = None
    backstop_ref: str | None = None
    backstop_price: str | None = None
    # The publisher's own stop level when ``stop_price`` is a converted one (BASIS_SHIFT), so an
    # amendment can tell a publisher tightening from a loosening.
    publisher_stop: str | None = None
    # The version-2 mapping entry (runtime.mapping.FamilyMapping JSON) the idea was opened under.
    # Approval governs new exposure only: exits and protective amendments on this idea use these
    # terms if the family later loses its approval or its entry.
    mapping_terms: str | None = None


class JournalEntry(StrictModel):
    seq: int
    at: datetime
    order_ref: str | None = None
    idea_id: str | None = None
    event: str
    detail: dict = Field(default_factory=dict)


class ExceptionRecord(StrictModel):
    id: int
    at: datetime
    kind: str
    idea_id: str | None = None
    order_ref: str | None = None
    detail: str
    resolved_at: datetime | None = None


def _row(model, row: sqlite3.Row, **json_fields):
    data = dict(row)
    for name in json_fields:
        data[name] = json.loads(data[name]) if data[name] else []
    return model.model_validate(data)


class ExecutionStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.tx() as c:
            c.executescript(SCHEMA)
            cols = {r["name"] for r in c.execute("PRAGMA table_info(exec_intents)")}
            for col in ("source_published_at", "entry_reference", "submitted_at"):
                if col not in cols:  # a store created before this column existed
                    c.execute(f"ALTER TABLE exec_intents ADD COLUMN {col} TEXT")
            # round 2, Part B: contract identity; multi-asset mapping: the gateway's plan
            for col in ("contract_key", "contract", "plan"):
                if col not in cols:
                    c.execute(f"ALTER TABLE exec_intents ADD COLUMN {col} TEXT")
            pcols = {r["name"] for r in c.execute("PRAGMA table_info(exec_positions)")}
            for col in ("protection", "contract_key", "contract", "protection_series",
                        "reference_key", "backstop_ref", "backstop_price", "publisher_stop", "mapping_terms"):
                if col not in pcols:
                    c.execute(f"ALTER TABLE exec_positions ADD COLUMN {col} TEXT")
            ocols = {r["name"] for r in c.execute("PRAGMA table_info(exec_orders)")}
            for col in ("contract_key", "condition"):
                if col not in ocols:
                    c.execute(f"ALTER TABLE exec_orders ADD COLUMN {col} TEXT")
            # Review F10: a fill an operator declared (not broker evidence). declared_quantity is
            # what was declared; quantity is the part not yet replaced by broker executions;
            # declared_state DECLARED | PARTIAL | KEPT | REPLACED.
            # Correction 1 of the counted-once fix: declared_rule marks the rows this version
            # writes (DECLARED_RULE); a row an earlier version wrote has none.
            fcols = {r["name"] for r in c.execute("PRAGMA table_info(exec_fills)")}
            for col, kind in (("declared_quantity", "INTEGER"), ("declared_state", "TEXT"),
                              ("declared_rule", "TEXT")):
                if col not in fcols:
                    c.execute(f"ALTER TABLE exec_fills ADD COLUMN {col} {kind}")

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=10000")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    @contextmanager
    def tx_immediate(self) -> Iterator[sqlite3.Connection]:
        """A transaction that takes SQLite's write lock (RESERVED, ``BEGIN IMMEDIATE``) before its
        first read: whatever it reads cannot be changed by another connection before it commits.
        A second writer waits (``busy_timeout``, 10 s) until this one commits, then reads the
        committed state. Used where a cap is checked and written in one step (an operator
        allocation of an execution, an operator release)."""
        conn = sqlite3.connect(str(self.path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=10000")
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    # ------------------------------------------------------------------ intents

    def insert_intent(self, c: sqlite3.Connection, intent: Intent) -> None:
        d = intent.model_dump(mode="json")
        d["gate_reasons"] = json.dumps(d["gate_reasons"])
        d["reasons"] = json.dumps(d["reasons"])
        cols = ",".join(d)
        c.execute(
            f"INSERT INTO exec_intents ({cols}) VALUES ({','.join('?' * len(d))})", list(d.values())
        )

    def intent(self, order_ref: str) -> Intent | None:
        with self.tx() as c:
            row = c.execute("SELECT * FROM exec_intents WHERE order_ref=?", (order_ref,)).fetchone()
        return _row(Intent, row, gate_reasons=1, reasons=1) if row else None

    def intents(self, states: frozenset[IntentState] | None = None) -> list[Intent]:
        with self.tx() as c:
            rows = c.execute("SELECT * FROM exec_intents ORDER BY created_at, rowid").fetchall()
        out = [_row(Intent, r, gate_reasons=1, reasons=1) for r in rows]
        return [i for i in out if states is None or i.state in states]

    def set_state(
        self,
        order_ref: str,
        state: IntentState,
        at: datetime,
        *,
        broker_status: str | None = None,
        reasons: list[str] | None = None,
        attempts_delta: int = 0,
        c: sqlite3.Connection | None = None,
    ) -> None:
        if c is None:
            with self.tx() as conn:
                self.set_state(order_ref, state, at, broker_status=broker_status,
                               reasons=reasons, attempts_delta=attempts_delta, c=conn)
            return
        c.execute(
            """UPDATE exec_intents SET state=?, broker_status=COALESCE(?, broker_status),
            reasons=COALESCE(?, reasons), attempts=attempts+?, updated_at=?
            WHERE order_ref=?""",
            (
                state.value,
                broker_status,
                json.dumps(reasons) if reasons is not None else None,
                attempts_delta,
                at.isoformat(),
                order_ref,
            ),
        )

    def committed_exit_quantity(self, idea_id: str, *, exclude_ref: str | None = None) -> int:
        """Quantity of the idea already committed to exits that may be live at the broker: every
        REDUCE / CLOSE intent that is not terminal (recorded, unknown outcome or working), less what
        it has filled. Protective children are sized to the position minus this (review R1)."""
        total = 0
        for i in self.intents(UNRESOLVED_STATES | {IntentState.WORKING}):
            if i.idea_id != idea_id or i.order_ref == exclude_ref:
                continue
            if i.action not in (Action.REDUCE, Action.CLOSE):
                continue
            total += max(i.quantity - self.filled_quantity(i.order_ref), 0)
        return total

    def set_intent_limit(self, order_ref: str, limit_price: str, at: datetime) -> None:
        """Re-price an exit that was never sent (review F8); nothing else changes a limit."""
        with self.tx() as c:
            c.execute(
                "UPDATE exec_intents SET limit_price=?, updated_at=? WHERE order_ref=?",
                (limit_price, at.isoformat(), order_ref),
            )

    def mark_submitted(self, order_ref: str, at: datetime) -> None:
        with self.tx() as c:
            c.execute(
                "UPDATE exec_intents SET attempts=attempts+1, submitted_at=?, updated_at=? "
                "WHERE order_ref=?",
                (at.isoformat(), at.isoformat(), order_ref),
            )

    # ------------------------------------------------------------------ orders

    def insert_order(self, c: sqlite3.Connection, row: OrderRow) -> None:
        d = row.model_dump(mode="json")
        c.execute(
            f"INSERT INTO exec_orders ({','.join(d)}) VALUES ({','.join('?' * len(d))})",
            list(d.values()),
        )

    def orders(self, intent_ref: str | None = None) -> list[OrderRow]:
        with self.tx() as c:
            if intent_ref is None:
                rows = c.execute("SELECT * FROM exec_orders ORDER BY rowid").fetchall()
            else:
                rows = c.execute(
                    "SELECT * FROM exec_orders WHERE intent_ref=? ORDER BY rowid", (intent_ref,)
                ).fetchall()
        return [_row(OrderRow, r) for r in rows]

    def order(self, order_ref: str) -> OrderRow | None:
        with self.tx() as c:
            row = c.execute("SELECT * FROM exec_orders WHERE order_ref=?", (order_ref,)).fetchone()
        return _row(OrderRow, row) if row else None

    def update_order(
        self,
        order_ref: str,
        at: datetime,
        *,
        status: str,
        quantity: int | None = None,
        stop_price: str | None = None,
        limit_price: str | None = None,
    ) -> None:
        with self.tx() as c:
            c.execute(
                """UPDATE exec_orders SET status=?, quantity=COALESCE(?,quantity),
                stop_price=COALESCE(?,stop_price), limit_price=COALESCE(?,limit_price), updated_at=?
                WHERE order_ref=?""",
                (status, quantity, stop_price, limit_price, at.isoformat(), order_ref),
            )

    # ------------------------------------------------------------------ fills and ledger

    def has_fill(self, exec_id: str) -> bool:
        with self.tx() as c:
            return (
                c.execute("SELECT 1 FROM exec_fills WHERE exec_id=?", (exec_id,)).fetchone()
                is not None
            )

    def filled_quantity(self, order_ref: str) -> int:
        with self.tx() as c:
            return c.execute(
                "SELECT COALESCE(SUM(quantity),0) FROM exec_fills WHERE order_ref=?", (order_ref,)
            ).fetchone()[0]

    def fills(self, order_ref: str | None = None) -> list[dict]:
        with self.tx() as c:
            if order_ref is None:
                rows = c.execute("SELECT * FROM exec_fills ORDER BY executed_at, rowid").fetchall()
            else:
                rows = c.execute(
                    "SELECT * FROM exec_fills WHERE order_ref=? ORDER BY executed_at, rowid",
                    (order_ref,),
                ).fetchall()
        return [dict(r) for r in rows]

    def apply_fill(
        self,
        *,
        exec_id: str,
        order: OrderRow,
        quantity: int,
        price: Decimal,
        executed_at: datetime,
        at: datetime,
        c: sqlite3.Connection | None = None,
        declared: bool = False,
        declared_total: int | None = None,
        replacements: list | None = None,
    ) -> LedgerPosition | None:
        """The only writer of follower quantities: one broker execution, applied exactly once.
        An exit fill larger than the position is recorded as it happened; the ledger stops at zero,
        the idea becomes REVERSED and a LEDGER_REVERSAL exception is opened in the same
        transaction (safety review R2). With ``c`` it runs inside the caller's transaction (an
        operator settlement applies its declared fill and its journal entry atomically).

        ``declared``: an operator's declared fill (review F10); ``declared_total`` the operator's
        TOTAL for the order (the broker's executions applied before it included), kept as its
        ``declared_quantity``. A broker execution of an order whose declared fill still counts is ONE
        fill with
        it, whichever arrives first. In the same transaction it first replaces that counted
        declared quantity (the declaration's ``quantity`` falls by it), and only what exceeds it
        moves the order and the position. Before, it was applied on top of the declaration, and
        the declaration was then dropped with an entry's sign: an exit's position was reduced
        twice (3 held, a reduce of 1 settled FILLED: 3, 2, 0 while the broker held 2), a full
        close opened a false LEDGER_REVERSAL, and an entry's ledger held both for a moment.

        ``replacements``: when given, (declared exec id, quantity) is appended for each counted
        declaration this execution replaced (the caller's FILL row says what moved and what was
        replaced). When something was replaced, a LEDGER_REVERSAL's text and journal row give
        the quantity that moved and the one replaced, with the declared row's id (before, the
        execution's whole quantity, which a reader would take as what went through flat). When
        nothing moved, the position's protection is kept, as ``set_declared_remainder`` keeps it
        when its change is 0 (correction 1)."""
        if c is None:
            with self.tx() as conn:
                return self.apply_fill(
                    exec_id=exec_id, order=order, quantity=quantity, price=price,
                    executed_at=executed_at, at=at, c=conn, declared=declared,
                    declared_total=declared_total, replacements=replacements,
                )
        if c.execute("SELECT 1 FROM exec_fills WHERE exec_id=?", (exec_id,)).fetchone():
            return None
        replaced = 0  # the counted declared quantity this broker execution replaces
        taken: list[tuple[str, int]] = []
        if not declared:
            for d in c.execute(
                "SELECT exec_id, quantity FROM exec_fills WHERE order_ref=? AND "
                "declared_quantity IS NOT NULL AND declared_state IN ('DECLARED','PARTIAL','KEPT') "
                "AND declared_rule IS NOT NULL AND quantity>0 ORDER BY rowid", (order.order_ref,),
            ).fetchall():
                take = min(quantity - replaced, d["quantity"])
                if take <= 0:
                    break
                c.execute("UPDATE exec_fills SET quantity=quantity-? WHERE exec_id=?",
                          (take, d["exec_id"]))
                replaced += take
                taken.append((d["exec_id"], take))
        if replacements is not None:
            replacements.extend(taken)
        moved = quantity - replaced
        c.execute(
            """INSERT INTO exec_fills
            (exec_id,order_ref,idea_id,role,side,quantity,price,executed_at)
            VALUES (?,?,?,?,?,?,?,?)""",
            (
                exec_id,
                order.order_ref,
                order.idea_id,
                order.role.value,
                order.side,
                quantity,
                str(price),
                executed_at.isoformat(),
            ),
        )
        if declared:
            c.execute(
                "UPDATE exec_fills SET declared_quantity=?, declared_state='DECLARED', "
                "declared_rule=? WHERE exec_id=?",
                (declared_total if declared_total is not None else quantity, DECLARED_RULE,
                 exec_id),
            )
        c.execute(
            "UPDATE exec_orders SET filled_quantity=filled_quantity+?, updated_at=? "
            "WHERE order_ref=?",
            (moved, at.isoformat(), order.order_ref),
        )
        pos = c.execute(
            "SELECT * FROM exec_positions WHERE idea_id=?", (order.idea_id,)
        ).fetchone()
        if pos is None:
            raise RuntimeError(f"fill for unknown idea {order.idea_id}")
        qty = pos["quantity"]
        avg = Decimal(pos["avg_price"]) if pos["avg_price"] else None
        excess = 0
        if order.role == Role.ENTRY:
            new_qty = qty + moved
            if replaced:  # the average of the entry fills still counted
                avg = self._counted_entry_average(c, order.idea_id) or avg
            else:
                avg = ((avg or Decimal(0)) * qty + price * quantity) / new_qty
        else:
            new_qty = qty - moved
            if new_qty < 0:
                excess, new_qty = -new_qty, 0
        status = "OPEN" if new_qty > 0 else ("REVERSED" if excess else "CLOSED")
        if moved == 0:
            status = pos["status"]  # wholly a declared fill already counted
        if excess:
            of = (f", of which {replaced} replaced the declared fill "
                  f"{', '.join(i for i, _ in taken)} still counted and {moved} moved the ledger"
                  if replaced else "")
            detail = (
                f"{order.role.value} {order.side} {quantity} @ {price} ({exec_id}){of} against a "
                f"follower position of {qty}: the account went through flat by {excess}. "
                "New exposure in this instrument is blocked until a human resolves this."
            )
            c.execute(
                "INSERT INTO exec_exceptions (at,kind,idea_id,order_ref,detail) "
                "VALUES (?,?,?,?,?)",
                (at.isoformat(), LEDGER_REVERSAL, order.idea_id, order.order_ref, detail),
            )
            self.log(
                at,
                LEDGER_REVERSAL,
                order_ref=order.order_ref,
                idea_id=order.idea_id,
                c=c,
                exec_id=exec_id,
                fill_quantity=moved,
                ledger_before=qty,
                excess=excess,
                **({"execution_quantity": quantity, "replaced": replaced,
                    "declared_exec_ids": [i for i, _ in taken]} if replaced else {}),
            )
        c.execute(
            "UPDATE exec_positions SET quantity=?, avg_price=?, status=?, "
            "protection=CASE WHEN ?=0 THEN protection ELSE 'UNKNOWN' END, updated_at=? "
            "WHERE idea_id=?",
            (
                new_qty,
                str(avg.quantize(Decimal("0.0001"))) if avg is not None else None,
                status,
                moved,
                at.isoformat(),
                order.idea_id,
            ),
        )
        row = c.execute(
            "SELECT * FROM exec_positions WHERE idea_id=?", (order.idea_id,)
        ).fetchone()
        return _row(LedgerPosition, row)

    # ------------------------------------------------------------------ operator attribution

    # The owner's decisions 61 (point 3) and 62 (point 4): the broker's own executions an operator
    # allocated to an idea after a manual exit. One row per allocation (execution, idea), which
    # exists at most once (UNIQUE) and is never amended: the exec_fills row it created
    # (``fill_exec_id``), the broker's execution id, the idea and that idea's TOTAL allocation of
    # the execution. Append-only (triggers); created on first use, so a store that never
    # attributes is unchanged. The caps (the sum over ideas within the execution's quantity; an
    # idea's allocation within what it holds) are read inside ``tx_immediate``, the same
    # transaction that writes the allocation.
    ATTRIBUTION_SCHEMA = """
    CREATE TABLE IF NOT EXISTS exec_attributions (
        fill_exec_id TEXT PRIMARY KEY,
        broker_exec_id TEXT NOT NULL,
        request_id TEXT NOT NULL,
        idea_id TEXT NOT NULL,
        quantity INTEGER NOT NULL CHECK (quantity > 0),
        price TEXT NOT NULL,
        executed_at TEXT NOT NULL,
        at TEXT NOT NULL,
        UNIQUE (broker_exec_id, idea_id)
    );
    CREATE INDEX IF NOT EXISTS exec_attributions_by_exec ON exec_attributions(broker_exec_id);
    CREATE TRIGGER IF NOT EXISTS exec_attributions_append_only_u BEFORE UPDATE
    ON exec_attributions BEGIN SELECT RAISE(ABORT, 'exec_attributions is append-only'); END;
    CREATE TRIGGER IF NOT EXISTS exec_attributions_append_only_d BEFORE DELETE
    ON exec_attributions BEGIN SELECT RAISE(ABORT, 'exec_attributions is append-only'); END;
    """

    @staticmethod
    def _has_attributions(c: sqlite3.Connection) -> bool:
        return c.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                         "AND name='exec_attributions'").fetchone() is not None

    def attributed_quantity(self, broker_exec_id: str,
                            c: sqlite3.Connection | None = None) -> int:
        """What operators have attributed of one broker execution so far, to every idea."""
        if c is None:
            with self.tx() as conn:
                return self.attributed_quantity(broker_exec_id, conn)
        if not self._has_attributions(c):
            return 0
        return c.execute("SELECT COALESCE(SUM(quantity),0) FROM exec_attributions "
                         "WHERE broker_exec_id=?", (broker_exec_id,)).fetchone()[0]

    def allocation(self, broker_exec_id: str, idea_id: str,
                   c: sqlite3.Connection | None = None) -> int | None:
        """The quantity already allocated of ``broker_exec_id`` to ``idea_id`` (None: none)."""
        if c is None:
            with self.tx() as conn:
                return self.allocation(broker_exec_id, idea_id, conn)
        if not self._has_attributions(c):
            return None
        row = c.execute("SELECT quantity FROM exec_attributions WHERE broker_exec_id=? AND "
                        "idea_id=?", (broker_exec_id, idea_id)).fetchone()
        return row[0] if row else None

    def attributed_exec_ids(self) -> set[str]:
        """Every broker execution an operator has attributed, in whole or in part."""
        with self.tx() as c:
            if not self._has_attributions(c):
                return set()
            return {r[0] for r in c.execute("SELECT DISTINCT broker_exec_id "
                                            "FROM exec_attributions")}

    def attributed_ideas(self) -> set[str]:
        """Every idea an operator has attributed an execution to."""
        with self.tx() as c:
            if not self._has_attributions(c):
                return set()
            return {r[0] for r in c.execute("SELECT DISTINCT idea_id FROM exec_attributions")}

    def attributions(self) -> list[dict]:
        with self.tx() as c:
            if not self._has_attributions(c):
                return []
            return [dict(r) for r in c.execute("SELECT * FROM exec_attributions ORDER BY rowid")]

    def ensure_attributions(self) -> None:
        """Create the attribution table if it does not exist yet (its own transaction, before
        the one that writes an attribution: a script cannot run inside a transaction)."""
        with self.tx() as c:
            if not self._has_attributions(c):
                c.executescript(self.ATTRIBUTION_SCHEMA)

    def record_attribution(self, c: sqlite3.Connection, *, fill_exec_id: str,
                           broker_exec_id: str, request_id: str, idea_id: str, quantity: int,
                           price: Decimal, executed_at: datetime, at: datetime) -> None:
        """Inside the caller's transaction, with the fill it created (``apply_fill``); the
        table must exist (``ensure_attributions``)."""
        c.execute(
            "INSERT INTO exec_attributions (fill_exec_id,broker_exec_id,request_id,idea_id,"
            "quantity,price,executed_at,at) VALUES (?,?,?,?,?,?,?,?)",
            (fill_exec_id, broker_exec_id, str(request_id), idea_id, quantity, str(price),
             executed_at.isoformat(), at.isoformat()),
        )

    # ------------------------------------------------------------------ declared fills (F10)

    def declared_fills(self, states=("DECLARED", "PARTIAL")) -> list[dict]:
        marks = ",".join("?" * len(states))
        with self.tx() as c:
            rows = c.execute(
                f"SELECT * FROM exec_fills WHERE declared_quantity IS NOT NULL "
                f"AND declared_state IN ({marks}) ORDER BY rowid", tuple(states),
            ).fetchall()
        return [dict(r) for r in rows]

    def order_fill_mismatches(self) -> list[tuple[str, str, int, int]]:
        """(order ref, idea, filled_quantity, the sum of its fills) for every order row whose
        fills do not sum to its filled quantity (correction 1's startup invariant)."""
        with self.tx() as c:
            rows = c.execute(
                "SELECT o.order_ref, o.idea_id, o.filled_quantity, "
                "COALESCE(SUM(f.quantity),0) AS fills FROM exec_orders o LEFT JOIN exec_fills f "
                "ON f.order_ref=o.order_ref GROUP BY o.order_ref "
                "HAVING o.filled_quantity != COALESCE(SUM(f.quantity),0) ORDER BY o.rowid",
            ).fetchall()
        return [(r["order_ref"], r["idea_id"], r["filled_quantity"], r["fills"]) for r in rows]

    def earlier_declared_fills(self) -> list[dict]:
        """The declared fills an earlier version wrote (no ``declared_rule``) that are not
        finished (DECLARED or PARTIAL): never processed until the operator has dealt with them."""
        with self.tx() as c:
            rows = c.execute(
                "SELECT * FROM exec_fills WHERE declared_quantity IS NOT NULL AND "
                "declared_rule IS NULL AND declared_state IN ('DECLARED','PARTIAL') ORDER BY rowid",
            ).fetchall()
        return [dict(r) for r in rows]

    def declared_fill(self, order_ref: str) -> dict | None:
        with self.tx() as c:
            row = c.execute(
                "SELECT * FROM exec_fills WHERE order_ref=? AND declared_quantity IS NOT NULL "
                "ORDER BY rowid DESC", (order_ref,),
            ).fetchone()
        return dict(row) if row else None

    def evidenced_fills(self, order_ref: str) -> list[dict]:
        """The broker's own executions applied for ``order_ref`` (declared fills excluded)."""
        with self.tx() as c:
            rows = c.execute(
                "SELECT * FROM exec_fills WHERE order_ref=? AND declared_quantity IS NULL "
                "ORDER BY executed_at, rowid", (order_ref,),
            ).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def _counted_entry_average(c: sqlite3.Connection, idea_id: str) -> Decimal | None:
        """The idea's average entry price from its fills still counted (declared ones for what
        they still count), or None when no entry counts. The fills are replayed in the order
        they were executed (broker time, then the order they were applied) with the rule
        ``apply_fill`` uses as they come: an entry is averaged in by its quantity, an exit
        leaves the average and lowers the quantity it weighs. Before correction 1 every entry
        fill was averaged and exits were ignored, so an entry after a partial exit was weighed
        against shares already sold (the review's example: 4 at 50, 2 sold, 2 at 52 gave 50.67
        where the incremental average is 51). The average feeds the risk gates (an add's held
        risk, the portfolio's exposure at cost)."""
        rows = c.execute(
            "SELECT role, quantity, price FROM exec_fills WHERE idea_id=? AND quantity>0 "
            "ORDER BY executed_at, rowid", (idea_id,),
        ).fetchall()
        held, cost, avg = 0, Decimal(0), None
        for r in rows:
            q, p = r["quantity"], Decimal(r["price"])
            if r["role"] == Role.ENTRY.value:
                held, cost = held + q, cost + p * q
                avg = cost / held
            elif held:
                held = max(held - q, 0)
                cost = avg * held
        return avg

    def set_declared_remainder(self, exec_id: str, remainder: int, state: str, at: datetime, *,
                               declared_quantity: int | None = None,
                               price: str | None = None,
                               rule: str | None = None,
                               c: sqlite3.Connection | None = None) -> int:
        """Replace (part of) a declared fill by broker evidence: its counted quantity becomes
        ``remainder`` and the order row and the idea's position move by the difference, with
        the order's own sign (an exit's declared fill no longer counted gives its shares
        back; before, it was taken a second time, as if it were an entry's); the position's
        average is recomputed from the fills still counted. Returns the change. With ``c``
        inside the caller's transaction (the evidence pass writes the row, its record and its
        journal row in one). ``rule``: re-bases the row under this version's rule (its mark,
        ``DECLARED_RULE``)."""
        if c is None:
            with self.tx() as conn:
                return self.set_declared_remainder(exec_id, remainder, state, at,
                                                   declared_quantity=declared_quantity,
                                                   price=price, rule=rule, c=conn)
        f = c.execute("SELECT * FROM exec_fills WHERE exec_id=?", (exec_id,)).fetchone()
        delta = remainder - f["quantity"]
        c.execute(
            "UPDATE exec_fills SET quantity=?, declared_state=?, "
            "declared_quantity=COALESCE(?, declared_quantity), price=COALESCE(?, price), "
            "declared_rule=COALESCE(?, declared_rule) WHERE exec_id=?",
            (remainder, state, declared_quantity, price, rule, exec_id),
        )
        c.execute(
            "UPDATE exec_orders SET filled_quantity=filled_quantity+?, updated_at=? "
            "WHERE order_ref=?", (delta, at.isoformat(), f["order_ref"]),
        )
        pos = c.execute(
            "SELECT quantity, status FROM exec_positions WHERE idea_id=?", (f["idea_id"],)
        ).fetchone()
        avg = self._counted_entry_average(c, f["idea_id"])
        sign = 1 if f["role"] == Role.ENTRY.value else -1
        raw = pos["quantity"] + sign * delta
        qty, excess = max(raw, 0), max(-raw, 0)
        status = pos["status"] if qty > 0 or pos["status"] != "OPEN" else "CLOSED"
        if excess:
            # Correction 1 (the review's floor): the change takes the idea through zero. Before,
            # the ledger stopped at zero silently; now as in apply_fill (safety review R2): the
            # idea is REVERSED and LEDGER_REVERSAL opens in the same transaction. (An entry whose
            # executions show less than declared after exits of the idea; settlement refuses an
            # exit's correction that would do it.)
            status = "REVERSED"
            c.execute(
                "INSERT INTO exec_exceptions (at,kind,idea_id,order_ref,detail) "
                "VALUES (?,?,?,?,?)",
                (at.isoformat(), LEDGER_REVERSAL, f["idea_id"], f["order_ref"],
                 (f"the declared fill {exec_id} of {f['order_ref']} ({f['role']}) now counts "
                  f"{remainder} instead of {f['quantity']} against a follower position of "
                  f"{pos['quantity']}: the account went through flat by {excess}. New exposure "
                  "in this instrument is blocked until a human resolves this.")),
            )
            self.log(at, LEDGER_REVERSAL, order_ref=f["order_ref"], idea_id=f["idea_id"], c=c,
                     exec_id=exec_id, counted_before=f["quantity"], counted=remainder,
                     ledger_before=pos["quantity"], excess=excess)
        c.execute(
            "UPDATE exec_positions SET quantity=?, avg_price=COALESCE(?, avg_price), "
            "status=?, protection=CASE WHEN ?=0 THEN protection ELSE 'UNKNOWN' END, "
            "updated_at=? WHERE idea_id=?",
            (qty, str(avg.quantize(Decimal("0.0001"))) if avg is not None else None,
             "OPEN" if qty > 0 else status, delta, at.isoformat(), f["idea_id"]),
        )
        return delta

    def adopt_earlier_declaration(self, exec_id: str, waiting: int, at: datetime,
                                  c: sqlite3.Connection) -> tuple[int, int]:
        """Correction 1, item 4: a verified clear of DECLARED_FILL_FROM_EARLIER_VERSION. The
        contract reconciled clean as it stands, so the ledger is kept and the earlier version's
        row is re-based under this version's rule without moving the position: it counts the
        larger of what it counted and the broker's executions of its order held meanwhile
        (``waiting``), which then replace it, and its total becomes the order's executions applied
        plus that. Inside the caller's transaction. Returns (counted, total)."""
        f = c.execute("SELECT * FROM exec_fills WHERE exec_id=?", (exec_id,)).fetchone()
        got = c.execute(
            "SELECT COALESCE(SUM(quantity),0) FROM exec_fills WHERE order_ref=? AND "
            "declared_quantity IS NULL", (f["order_ref"],),
        ).fetchone()[0]
        counted = max(f["quantity"], waiting)
        c.execute(
            "UPDATE exec_fills SET quantity=?, declared_quantity=?, declared_state='PARTIAL', "
            "declared_rule=? WHERE exec_id=?", (counted, got + counted, DECLARED_RULE, exec_id),
        )
        c.execute(
            "UPDATE exec_orders SET filled_quantity=filled_quantity+?, updated_at=? "
            "WHERE order_ref=?", (counted - f["quantity"], at.isoformat(), f["order_ref"]),
        )
        return counted, got + counted

    def insert_position(self, c: sqlite3.Connection, pos: LedgerPosition) -> None:
        d = pos.model_dump(mode="json")
        c.execute(
            f"INSERT INTO exec_positions ({','.join(d)}) VALUES ({','.join('?' * len(d))})",
            list(d.values()),
        )

    def position(self, idea_id: str) -> LedgerPosition | None:
        with self.tx() as c:
            row = c.execute("SELECT * FROM exec_positions WHERE idea_id=?", (idea_id,)).fetchone()
        return _row(LedgerPosition, row) if row else None

    def positions(self) -> list[LedgerPosition]:
        with self.tx() as c:
            rows = c.execute("SELECT * FROM exec_positions ORDER BY idea_id").fetchall()
        return [_row(LedgerPosition, r) for r in rows]

    def update_position(self, idea_id: str, at: datetime, **fields) -> None:
        allowed = {"status", "stop_price", "target_price", "protection", "backstop_price",
                   "publisher_stop", "mapping_terms"}
        if not fields or set(fields) - allowed:
            raise ValueError(f"only {allowed} may be set directly; quantities change through fills")
        sets = ",".join(f"{k}=?" for k in fields)
        with self.tx() as c:
            c.execute(
                f"UPDATE exec_positions SET {sets}, updated_at=? WHERE idea_id=?",
                [*fields.values(), at.isoformat(), idea_id],
            )

    def set_stop_ref(self, c: sqlite3.Connection, idea_id: str, stop_ref: str, at: datetime) -> None:
        """The idea's protective stop is now the order ``stop_ref`` (a stop placed again after the
        one cancelled for an exit; coordinator ``_restore_stop``). Inside the caller's transaction,
        with that order's write-ahead row."""
        c.execute(
            "UPDATE exec_positions SET stop_ref=?, updated_at=? WHERE idea_id=?",
            (stop_ref, at.isoformat(), idea_id),
        )

    # ------------------------------------------------------------------ journal and exceptions

    def log(
        self,
        at: datetime,
        event: str,
        *,
        order_ref: str | None = None,
        idea_id: str | None = None,
        c: sqlite3.Connection | None = None,
        **detail,
    ) -> None:
        args = (
            at.isoformat(),
            order_ref,
            idea_id,
            event,
            json.dumps(detail, default=str, sort_keys=True),
        )
        sql = "INSERT INTO exec_journal (at,order_ref,idea_id,event,detail) VALUES (?,?,?,?,?)"
        if c is not None:
            c.execute(sql, args)
            return
        with self.tx() as conn:
            conn.execute(sql, args)

    def journal_since(self, seq: int, events: tuple[str, ...]) -> list[JournalEntry]:
        """Journal rows after ``seq`` with one of ``events``, in order (a range on the primary
        key: the cost follows the rows added since, not the length of the journal)."""
        marks = ",".join("?" * len(events))
        with self.tx() as c:
            rows = c.execute(
                f"SELECT * FROM exec_journal WHERE seq > ? AND event IN ({marks}) ORDER BY seq",
                (seq, *events),
            ).fetchall()
        return [
            JournalEntry(seq=r["seq"], at=r["at"], order_ref=r["order_ref"], idea_id=r["idea_id"],
                         event=r["event"], detail=json.loads(r["detail"]))
            for r in rows
        ]

    def intents_for(self, refs: set[str]) -> list[Intent]:
        """The intents with these refs, in the order of ``intents()``."""
        if not refs:
            return []
        marks = ",".join("?" * len(refs))
        with self.tx() as c:
            rows = c.execute(
                f"SELECT * FROM exec_intents WHERE order_ref IN ({marks}) ORDER BY created_at, rowid",
                tuple(refs),
            ).fetchall()
        return [_row(Intent, r, gate_reasons=1, reasons=1) for r in rows]

    def journal(self, order_ref: str | None = None) -> list[JournalEntry]:
        with self.tx() as c:
            if order_ref is None:
                rows = c.execute("SELECT * FROM exec_journal ORDER BY seq").fetchall()
            else:
                rows = c.execute(
                    "SELECT * FROM exec_journal WHERE order_ref=? ORDER BY seq", (order_ref,)
                ).fetchall()
        return [
            JournalEntry(
                seq=r["seq"],
                at=r["at"],
                order_ref=r["order_ref"],
                idea_id=r["idea_id"],
                event=r["event"],
                detail=json.loads(r["detail"]),
            )
            for r in rows
        ]

    def raise_exception(
        self,
        at: datetime,
        kind: str,
        detail: str,
        *,
        idea_id: str | None = None,
        order_ref: str | None = None,
        c: sqlite3.Connection | None = None,
    ) -> bool:
        """Open an exception record unless the same kind is already open for this idea/order.
        With ``c`` inside the caller's transaction."""
        if c is None:
            with self.tx() as conn:
                return self.raise_exception(at, kind, detail, idea_id=idea_id,
                                            order_ref=order_ref, c=conn)
        open_ = c.execute(
            "SELECT 1 FROM exec_exceptions WHERE kind=? AND idea_id IS ? AND order_ref IS ? "
            "AND resolved_at IS NULL",
            (kind, idea_id, order_ref),
        ).fetchone()
        if open_:
            return False
        c.execute(
            "INSERT INTO exec_exceptions (at,kind,idea_id,order_ref,detail) VALUES (?,?,?,?,?)",
            (at.isoformat(), kind, idea_id, order_ref, detail),
        )
        return True

    def resolve_exceptions(
        self, at: datetime, kind: str, *, idea_id: str | None = None, order_ref: str | None = None,
        c: sqlite3.Connection | None = None,
    ) -> int:
        """Resolve the open exceptions of ``kind`` for ``idea_id`` (and, when given, only those
        recorded against ``order_ref``). With ``c`` inside the caller's transaction."""
        sql = (
            "UPDATE exec_exceptions SET resolved_at=? WHERE kind=? AND idea_id IS ? "
            "AND resolved_at IS NULL"
        )
        args: list = [at.isoformat(), kind, idea_id]
        if order_ref is not None:
            sql += " AND order_ref=?"
            args.append(order_ref)
        if c is not None:
            return c.execute(sql, args).rowcount
        with self.tx() as conn:
            return conn.execute(sql, args).rowcount

    def open_exception_refs(self, kinds: tuple[str, ...]) -> list[tuple[str, str | None, str | None]]:
        """(kind, idea_id, order_ref) of every open record of these kinds, in one query."""
        if not kinds:
            return []
        marks = ",".join("?" * len(kinds))
        with self.tx() as c:
            rows = c.execute(
                "SELECT kind, idea_id, order_ref FROM exec_exceptions "
                f"WHERE resolved_at IS NULL AND kind IN ({marks})", kinds,
            ).fetchall()
        return [(r["kind"], r["idea_id"], r["order_ref"]) for r in rows]

    def update_exception_detail(self, kind: str, detail: str, *, idea_id: str | None = None,
                                order_ref: str | None = None,
                                c: sqlite3.Connection | None = None) -> bool:
        """Replace the text of the open record of ``kind`` for this idea/order (True when it
        changed). Used only where a record's text must follow its condition. With ``c`` inside
        the caller's transaction."""
        if c is None:
            with self.tx() as conn:
                return self.update_exception_detail(kind, detail, idea_id=idea_id,
                                                    order_ref=order_ref, c=conn)
        return c.execute(
            "UPDATE exec_exceptions SET detail=? WHERE kind=? AND idea_id IS ? AND "
            "order_ref IS ? AND resolved_at IS NULL AND detail != ?",
            (detail, kind, idea_id, order_ref, detail),
        ).rowcount > 0

    def exceptions(self, *, open_only: bool = False) -> list[ExceptionRecord]:
        with self.tx() as c:
            rows = c.execute("SELECT * FROM exec_exceptions ORDER BY id").fetchall()
        out = [ExceptionRecord.model_validate(dict(r)) for r in rows]
        return [e for e in out if not open_only or e.resolved_at is None]

    def exception(self, exc_id: int) -> ExceptionRecord | None:
        with self.tx() as c:
            row = c.execute("SELECT * FROM exec_exceptions WHERE id=?", (exc_id,)).fetchone()
        return ExceptionRecord.model_validate(dict(row)) if row else None

    def resolve_exception_id(self, exc_id: int, at: datetime, c: sqlite3.Connection) -> bool:
        """Resolve one open exception record (operator actions; inside the caller's transaction)."""
        return c.execute(
            "UPDATE exec_exceptions SET resolved_at=? WHERE id=? AND resolved_at IS NULL",
            (at.isoformat(), exc_id),
        ).rowcount == 1
