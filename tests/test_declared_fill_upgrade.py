"""Declarations main's code wrote and did not finish are identified and left alone after an upgrade.

The review of e26e2c6 (section 5): a FILLED declaration recorded by main holds the declared PART as
``declared_quantity`` (not the order's total), and main applied the broker's executions on top and
moved a declared remainder with an entry's sign. Read with this version's rule such a row moves the
ledger above the broker at the first sync (class 2), or silently swallows an execution main would
have raised a false LEDGER_REVERSAL for (class 3). Now (correction 1, item 4; the owner's DECIDED 78
point 2) every row this version writes carries a mark, and from the first sync every unfinished
declared row without it is named by a blocking DECLARED_FILL_FROM_EARLIER_VERSION, its quantities
are left alone and its order's executions wait, until the operator re-bases it: with the order's
total (accepted only if the ledger then agrees with the broker), or with a clear once the contract
reconciles clean as it stands. Rows main finished (REPLACED) are not touched.

The journals are main's own: written by main's code (c8df521) from a scratch export, dumped as SQL
(tests/fixtures/declared_fill_main_c8df521, generator beside them). Invented sequences, the
simulated broker, an invented ticker; nothing imports the broker SDK."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest
from execution_harness import INSTRUMENT, Harness
from test_declared_fill_counted_once import NOTE, OP, P1, XREF, broker_of, cyc, ledger_of
from test_declared_fill_give_back_gate import assert_protection_bounded, blocking_records, hand_sell

from tradingbot.execution import coordinator as C
from tradingbot.execution import operator_catalog as cat
from tradingbot.execution import settlement as S
from tradingbot.execution.sim_broker import SimBroker
from tradingbot.execution.store import DECLARED_RULE
from tradingbot.models import MockPolicy

FIX = Path(__file__).parent / "fixtures" / "declared_fill_main_c8df521"
DECL = "OPERATOR:inv-rq-main"
# What main's code left (fixtures): (ledger, broker, declared row (counted, declared, state)).
LEFT = {
    "class1": (2, 2, (1, 1, "DECLARED")),  # no execution of the order before the declaration
    "class2a": (1, 1, (2, 2, "DECLARED")),  # one before; main kept the part (2 of 3) as total
    "class2b": (0, 1, (1, 2, "PARTIAL")),  # the same after main's next sync (entry's sign)
    "class3": (0, 2, (1, 2, "PARTIAL")),  # an execution applied on top, then PARTIAL
    "class4": (0, 2, (0, 1, "REPLACED")),  # finished by main (counted twice already)
}


def from_main(tmp_path, name: str) -> Harness:
    """A new version starting on the journal main's code wrote (the store and the simulated
    broker's file), its clock after main's last row."""
    for db in ("exec", "broker"):
        con = sqlite3.connect(str(tmp_path / f"{db}.sqlite3"))
        con.executescript((FIX / f"{name}_{db}.sql").read_text())
        con.close()
    h = Harness(tmp_path, policy=MockPolicy(quantity=4, quantity_per_add=2,
                                            max_notional_usd=Decimal(1000)))
    con = sqlite3.connect(str(tmp_path / "exec.sqlite3"))
    last = max(datetime.fromisoformat(r[0]) for r in con.execute("SELECT at FROM exec_journal"))
    con.close()
    h.clock.advance((last - h.clock.now()).total_seconds())
    return h


def row(h) -> dict:
    [d] = [r for r in h.coord.store.fills(XREF) if r["declared_quantity"] is not None]
    return d


def counted(d) -> tuple:
    return d["quantity"], d["declared_quantity"], d["declared_state"]


def flags(h) -> list:
    return [e for e in h.coord.store.exceptions(open_only=True)
            if e.kind == C.DECLARED_FILL_FROM_EARLIER_VERSION]


def waiting(h) -> list[str]:
    return [f.exec_id for f in SimBroker.executions(h.broker)
            if f.order_ref == XREF and not h.coord.store.has_fill(f.exec_id)]


def settle_total(h, total: int, rid: str):
    price = str(next(f.price for f in SimBroker.executions(h.broker) if f.order_ref == XREF))
    return S.settle_intent(h.coord, request_id=rid, order_ref=XREF, outcome="FILLED",
                           quantity=total, avg_price=price,
                           confirmation=cat.settle_phrase(XREF, "FILLED", total, price),
                           note=NOTE, operator=OP)


def clear_flag(h, rid: str):
    [e] = flags(h)
    return S.clear_exception(h.coord, request_id=rid, exc_id=e.id, kind=e.kind,
                             confirmation=cat.clear_phrase(e.id, e.kind), note=NOTE, operator=OP)


def test_the_fixtures_are_what_mains_code_left():
    for name, (ledger, broker, decl) in LEFT.items():
        con = sqlite3.connect(":memory:")
        con.executescript((FIX / f"{name}_exec.sql").read_text())
        assert con.execute("SELECT quantity FROM exec_positions").fetchone()[0] == ledger, name
        cols = [r[1] for r in con.execute("PRAGMA table_info(exec_fills)")]
        assert "declared_rule" not in cols  # main's schema: no mark
        assert con.execute("SELECT quantity, declared_quantity, declared_state FROM exec_fills "
                           "WHERE exec_id=?", (DECL,)).fetchone() == decl, name
        con.close()
        con = sqlite3.connect(":memory:")
        con.executescript((FIX / f"{name}_broker.sql").read_text())
        assert con.execute("SELECT SUM(quantity) FROM sim_contract_positions").fetchone()[0] \
            == broker, name
        con.close()


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("name", ["class1", "class2a", "class2b", "class3"])
def test_an_unfinished_row_main_wrote_is_named_and_its_quantities_left_alone(tmp_path, name,
                                                                             restart):
    # The broker now reports every execution of the order. At the first sync the row is named
    # by a blocking record; nothing of it or of its order moves, a restart included.
    ledger, broker, decl = LEFT[name]
    h = from_main(tmp_path, name)
    held = waiting(h)
    cyc(h)
    [e] = flags(h)
    assert e.order_ref == XREF and e.idea_id == P1 and DECL in e.detail
    assert f"{len(held)} reported and waiting" in e.detail
    assert e.kind in C.INSTRUMENT_BLOCKING_KINDS and e in blocking_records(h)
    assert cat.action_for(e.kind)[0] == cat.CLEAR
    d = row(h)
    assert counted(d) == decl and d["declared_rule"] is None
    assert ledger_of(h) == ledger and broker_of(h) == broker and waiting(h) == held
    if restart:
        h.restart()
    cyc(h, 3)
    assert counted(row(h)) == decl and ledger_of(h) == ledger and waiting(h) == held
    assert len(flags(h)) == 1
    assert h.events(XREF).count(C.DECLARED_FILL_FROM_EARLIER_VERSION) == 1  # not once per sync
    assert "LEDGER_REVERSAL" not in h.events()
    assert_protection_bounded(h)
    h.coord.close()


def test_a_row_main_finished_is_not_touched(tmp_path):
    # Class 4: REPLACED by main (counted twice: ledger 0 while the broker holds 2). Not an
    # unfinished declaration: no record, nothing moves; reconciliation shows the difference, as
    # the upgrade check in docs/OPERATIONS.md tells the operator.
    h = from_main(tmp_path, "class4")
    cyc(h, 3)
    assert not flags(h) and counted(row(h)) == LEFT["class4"][2]
    assert ledger_of(h) == 0 and broker_of(h) == 2
    report = h.coord.reconcile()
    assert "UNEXPLAINED_BROKER_POSITION" in {d.kind.value for d in report.blocking}
    h.coord.close()


@pytest.mark.parametrize("restart", [False, True])
def test_class1_dealt_with_by_its_total(tmp_path, restart):
    h = from_main(tmp_path, "class1")
    cyc(h)
    assert settle_total(h, 1, "inv-rq-up1").status == "APPLIED"
    d = row(h)
    assert d["declared_rule"] == DECLARED_RULE and counted(d) == (1, 1, "PARTIAL")
    assert not flags(h) and C.EARLIER_DECLARATION_REBASED in h.events(XREF)
    if restart:
        h.restart()
    cyc(h, 3)
    assert counted(row(h)) == (0, 1, "REPLACED") and not waiting(h)
    assert ledger_of(h) == 2 == broker_of(h) and h.coord.store.filled_quantity(XREF) == 1
    assert "LEDGER_REVERSAL" not in h.events()
    h.coord.close()


def test_class2_its_part_is_refused_its_total_accepted(tmp_path):
    # Main kept the declared part (2 of the order's 3): settling 2 again is refused (below the
    # broker's executions, the waiting ones included); the order's total re-bases it.
    h = from_main(tmp_path, "class2a")
    cyc(h)
    res = settle_total(h, 2, "inv-rq-up2a")
    assert res.status == "REFUSED" and "CORRECTION_BELOW_BROKER_EVIDENCE:2<3" in res.reasons
    assert counted(row(h)) == LEFT["class2a"][2]
    assert settle_total(h, 3, "inv-rq-up2b").status == "APPLIED"
    cyc(h, 3)
    assert counted(row(h)) == (0, 3, "REPLACED")
    assert ledger_of(h) == 1 == broker_of(h) and h.coord.store.filled_quantity(XREF) == 3
    h.coord.close()


@pytest.mark.parametrize("name", ["class2b", "class3"])
def test_a_ledger_main_left_wrong_needs_the_account_fixed_by_hand_first(tmp_path, name):
    # Main's own errors left the ledger below the broker (0 against 1 or 2). No total can make
    # them agree, and the contract does not reconcile clean: both ways out are refused until
    # the difference is traded at the broker by hand; then the clear keeps the ledger and the
    # waiting executions replace the declaration, moving nothing.
    ledger, broker, _decl = LEFT[name]
    h = from_main(tmp_path, name)
    cyc(h)
    total = row(h)["quantity"] + sum(f["quantity"] for f in h.coord.store.evidenced_fills(XREF)) \
        + sum(f.quantity for f in SimBroker.executions(h.broker)
              if f.order_ref == XREF and not h.coord.store.has_fill(f.exec_id)) - 1
    res = settle_total(h, max(total, 1), "inv-rq-wrong")
    assert res.status == "REFUSED"
    res = clear_flag(h, "inv-rq-clear-early")
    assert res.status == "REFUSED" and res.reasons[0].startswith("CONTRACT_NOT_CLEAN")
    hand_sell(h, broker - ledger)
    cyc(h)
    assert broker_of(h) == ledger
    res = clear_flag(h, "inv-rq-clear")
    assert res.status == "APPLIED", res.reasons
    d = row(h)
    assert d["declared_rule"] == DECLARED_RULE and not flags(h)
    cyc(h, 3)
    assert row(h)["declared_state"] == "REPLACED" and not waiting(h)
    assert ledger_of(h) == ledger == broker_of(h)
    assert "LEDGER_REVERSAL" not in h.events()
    h.coord.close()


def test_class1_dealt_with_by_a_clear(tmp_path):
    h = from_main(tmp_path, "class1")
    cyc(h)
    res = clear_flag(h, "inv-rq-clear1")
    assert res.status == "APPLIED", res.reasons
    assert counted(row(h)) == (1, 1, "PARTIAL") and row(h)["declared_rule"] == DECLARED_RULE
    cyc(h, 3)
    assert counted(row(h)) == (0, 1, "REPLACED")
    assert ledger_of(h) == 2 == broker_of(h)
    h.coord.close()


def test_new_exposure_in_the_contract_is_refused_while_it_is_open(tmp_path):
    from execution_harness import open_action
    h = from_main(tmp_path, "class1")
    cyc(h)
    contract = h.broker.resolve(INSTRUMENT)
    assert h.coord._instrument_block(contract) in C.INSTRUMENT_BLOCKING_KINDS
    out = h.execute("p9", open_action())
    assert out.state.value == "REFUSED"
    h.coord.close()


def test_a_crash_between_the_record_and_its_journal_row_loses_neither(tmp_path, monkeypatch):
    # Correction 2 (the review of 602dfc3, section 7): the earlier version's record and its
    # journal row are one transaction. Before, a crash between them lost the journal row for
    # good: the record stood, so the next raise returned False and nothing was journaled.
    from tradingbot.execution.sim_broker import SimulatedCrash
    h = from_main(tmp_path, "class1")
    store_cls = type(h.coord.store)
    real = store_cls.log

    def crash(self, at, event, **kw):
        if event == C.DECLARED_FILL_FROM_EARLIER_VERSION:
            raise SimulatedCrash("invented: the process dies writing the journal row")
        return real(self, at, event, **kw)

    monkeypatch.setattr(store_cls, "log", crash)
    with pytest.raises(SimulatedCrash):
        cyc(h)
    assert not flags(h)  # the record went with its journal row
    monkeypatch.undo()
    h.restart()
    cyc(h)
    assert len(flags(h)) == 1
    assert h.events(XREF).count(C.DECLARED_FILL_FROM_EARLIER_VERSION) == 1
    h.coord.close()
