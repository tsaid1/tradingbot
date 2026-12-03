"""paper-portfolio-1, a sale by hand (PF3 part 2): the owner's steps in TWS on the fake broker and a
row of what each record shows. Shared by the manual-sale tests and the rehearsal; invented data only.

The owner's steps (docs/RUNTIME.md, paper portfolio mode, "A sale by hand"): set the paper HALT;
reduce (or cancel) the idea's stop and target in TWS by the shares he will sell; sell by hand; queue
the attribution with ``tb_operator.py attribute``; remove the HALT (the service stopped, then
started). The fake's order of client 0 stands for an order he places in TWS.
"""
from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from _ibkr_fake_tws_orders import FakeOrder
from ibapi.protobuf.Order_pb2 import Order as OrderProto

from tradingbot.execution import operator_catalog as cat
from tradingbot.runtime import operator_actions as Q
from tradingbot.runtime import paper as P

NOTE = "sold by hand in TWS under the paper HALT; stop and target reduced first"


def orders_of(run, ref: str) -> dict[str, int]:
    """The fake's order ids of the entry ``ref``'s stop ("STP") and target ("TGT"), working or not."""
    out = {}
    for fo in run.tws.orders.values():
        if fo.order.orderRef.endswith((f"{ref}.STP", f"{ref}.TGT")):
            out["STP" if fo.order.orderType == "STP" else "TGT"] = fo.order_id
    return out


def idea_id(run, ref: str) -> str:
    return next(p.idea_id for p in run.service.coordinator.store.positions()
                if (p.stop_ref or "").startswith(f"{ref}.")
                or (p.target_ref or "").startswith(f"{ref}."))


def amend_in_tws(run, order_id: int, qty: int) -> None:
    """The owner changes the quantity of one of the bot's orders in TWS: the broker echoes it."""
    fo = run.tws.orders[order_id]
    fo.order.totalQuantity = str(qty)
    run.tws.announce(fo)


def cancel_in_tws(run, order_id: int) -> None:
    fo = run.tws.orders[order_id]
    run.tws._set(fo, "Cancelled")
    run.tws.push(run.tws._status(fo))


def by_hand(run, qty: int, side: str = "SELL") -> str:
    """The owner's own order in TWS (client 0, no reference), filled at once; its execution id."""
    tws = run.tws
    oid = max(tws.orders) + 1000
    tws.orders[oid] = FakeOrder(order_id=oid, client_id=0, perm_id=next(tws._perm),
                                contract=next(iter(tws.orders.values())).contract,
                                order=OrderProto(action=side, totalQuantity=str(qty),
                                                 orderType="LMT",
                                                 lmtPrice=tws.bid if side == "SELL" else tws.ask,
                                                 tif="DAY"),
                                transmit_present=True, held=False, status="Submitted")
    return tws.fill(oid, qty, tws.bid if side == "SELL" else tws.ask)


def halt_on(run) -> None:
    (run.root / "state" / P.PAPER_HALT_FILE).write_text("set by the owner for a sale by hand\n")


def halt_off_and_start(run) -> None:
    """The HALT is removed with the service stopped; then the service starts again."""
    run.service.close()
    run.service = None
    (run.root / "state" / P.PAPER_HALT_FILE).unlink()
    run.start_service()


def queue_attribution(run, idea: str, executions: dict[str, int], *, note: str = NOTE) -> int:
    """``tb_operator.py attribute <idea> <exec>=<qty>`` as the CLI queues it (the queue created
    once with ``init``); the paper service applies it. Returns the request id."""
    path = run.service.config.operator_db if run.service is not None else run.config.operator_db
    queue = Q.OperatorQueue(path) if path.exists() else Q.OperatorQueue.initialise(path)
    return queue.enqueue(at=datetime.now(UTC), operator="owner", origin="cli",
                         action=Q.ATTRIBUTE, target=idea,
                         outcome=cat.executions_text(executions), note=note,
                         confirmation=cat.attribute_phrase(idea, executions))


def requests(run) -> list[dict]:
    return Q.OperatorQueue(run.service.config.operator_db).requests()


def sells_by_idea(run, refs: dict[str, str]) -> dict[str, dict[str, int]]:
    """Working SELLs at the fake broker per idea name (stop, target), from the fake's own record."""
    out = {name: {"STP": 0, "TGT": 0} for name in refs}
    for fo in run.tws.orders.values():
        if not (fo.working and fo.order.action == "SELL"):
            continue
        for name, ref in refs.items():
            if fo.order.orderRef.endswith((f"{ref}.STP", f"{ref}.TGT")):
                kind = "STP" if fo.order.orderType == "STP" else "TGT"
                out[name][kind] = int(Decimal(fo.order.totalQuantity) - fo.filled)
    return out


def row(run, label: str, refs: dict[str, str]) -> dict:
    """Ledger, campaign journal's implied position, broker position and the remaining stops (and
    targets) side by side, from the core's ledger, the session's journal and the fake's record."""
    ledger = {}
    for name, ref in refs.items():
        try:
            ledger[name] = int(run.service.coordinator.store.position(idea_id(run, ref)).quantity)
        except StopIteration:
            ledger[name] = 0
    implied = run.broker.position_agreement(read=False)["implied"]
    sells = sells_by_idea(run, refs)
    working = sum(max(v["STP"], v["TGT"]) for v in sells.values())
    broker = run.broker_position()
    return {"step": label, "ledger": ledger, "ledger_total": sum(ledger.values()),
            "journal_implied": None if implied is None else int(implied), "broker": broker,
            "stops": {k: v["STP"] for k, v in sells.items()},
            "targets": {k: v["TGT"] for k, v in sells.items()},
            "working_sells": working, "excess": max(working - broker, 0),
            "exposure_halt": run.broker.exposure_halt is not None,
            "paper_halt": run.broker.halted() is not None}
