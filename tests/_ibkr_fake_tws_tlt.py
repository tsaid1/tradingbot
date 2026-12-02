"""The repeatable TLT session's side of the scripted fake TWS. Requires the real ``ibapi`` (import
after importorskip). Every answer is a protobuf frame decoded by the REAL EReader / Decoder path.
Test-only synthetic data.

Each question only a real session can answer is a KNOB here, so that both (or every) possible
broker behaviours are encoded and the tests cover each:

* the precaution box in the config answer (``bypass``: True, False, or absent);
* what TWS does to a bracket child when its parent is cancelled (``child_on_parent_cancel``:
  cancel it at once, keep it working, or cancel it ``child_cancel_delay`` seconds later);
* an order placed BY HAND in TWS (client id 0), its cancel by hand, and whether completed orders
  answer it with ``apiOnly`` set (``manual_in_api_only``);
* after a reconnect: the row keeps or loses its client id (``strip_client_id_on_reconnect``), TWS
  cancels the client's orders at the disconnect (``cancel_on_disconnect``), or the order vanishes
  from every view (``vanish_on_disconnect``);
* a cancel of an ENDED order answered with 161, with 10147 (as an unknown id), or not at all
  (``ended_cancel_answer``); an unknown id answered with 10147 or not at all
  (``unknown_cancel_answer``); the ended order listed once more as working by the next open-orders
  read (``relist_ended``).
"""
from __future__ import annotations

import threading
from decimal import Decimal

from _ibkr_fake_tws import FakeConnection, error_frame, frame
from _ibkr_fake_tws_orders import TERMINAL, FakeOrder, FakeOrderTws
from ibapi.message import IN
from ibapi.protobuf.ApiConfig_pb2 import ApiConfig
from ibapi.protobuf.ApiPrecautionsConfig_pb2 import ApiPrecautionsConfig
from ibapi.protobuf.ApiSettingsConfig_pb2 import ApiSettingsConfig
from ibapi.protobuf.CompletedOrder_pb2 import CompletedOrder
from ibapi.protobuf.CompletedOrdersEnd_pb2 import CompletedOrdersEnd
from ibapi.protobuf.ConfigResponse_pb2 import ConfigResponse
from ibapi.protobuf.Contract_pb2 import Contract as ContractProto
from ibapi.protobuf.Order_pb2 import Order as OrderProto
from ibapi.protobuf.OrderState_pb2 import OrderState

from tradingbot.ibkr_orders.mapping import ORDER_CANCELLED_CODE

TLT_CON_ID = 15547841
MANUAL_KEY = -1000  # the order by hand: TWS gives it no API order id (0)
TEXT_161 = "Cancel attempted when order is not in a cancellable state."
TEXT_10147 = "OrderId {} that needs to be cancelled is not found."


class FakeTltTws(FakeOrderTws):
    def __init__(self) -> None:
        super().__init__()
        self.bid, self.ask, self.last = 88.10, 88.11, 88.10
        self.autofill = True  # a marketable entry or close fills at once
        self.bypass: bool | None = True
        self.child_on_parent_cancel = "cancel"  # "cancel" | "keep" | "late"
        self.child_cancel_delay = 0.1
        self.no_fill_refs: set[str] = set()  # these core refs never fill by themselves
        self.manual_in_api_only = False
        self.strip_client_id_on_reconnect = False
        self.cancel_on_disconnect = False
        self.vanish_on_disconnect = False
        self.ended_cancel_answer = "161"  # "161" | "10147" | "none"
        self.unknown_cancel_answer = "10147"  # "10147" | "none"
        self.relist_ended = False
        self._relist: set[int] = set()
        self.stripped: set[int] = set()
        self.cancels: list[tuple[int, str]] = []  # (order id, what the fake did)
        self.on["REQ_CONFIG"] = FakeTltTws.config_handler
        self.on["CANCEL_ORDER"] = FakeTltTws.cancel
        self.on["REQ_COMPLETED_ORDERS"] = FakeTltTws.completed_handler
        self.on["REQ_ALL_OPEN_ORDERS"] = FakeTltTws.all_open_orders
        self.on["PLACE_ORDER"] = FakeTltTws.place

    # ------------------------------------------------------------------ connections
    def connection_factory(self, host: str, port: int) -> FakeConnection:
        conn = super().connection_factory(host, port)
        real = conn.disconnect

        def disconnect() -> None:
            was_open = conn._open
            real()
            if was_open:
                self.client_gone()

        conn.disconnect = disconnect  # type: ignore[method-assign]
        return conn

    def client_gone(self) -> None:
        for fo in list(self.orders.values()):
            if fo.client_id == 0 or fo.status in TERMINAL:
                continue
            if self.cancel_on_disconnect:
                self._set(fo, "Cancelled")
            elif self.vanish_on_disconnect:
                fo.hidden = True
                fo.status = "Gone"
            if self.strip_client_id_on_reconnect:
                self.stripped.add(fo.order_id)

    def _order_of(self, fo: FakeOrder, account: str | None = None) -> OrderProto:
        o = super()._order_of(fo, account)
        if fo.order_id in self.stripped:
            o.ClearField("clientId")
        return o

    @staticmethod
    def config_handler(s: FakeTltTws, conn: FakeConnection, req) -> None:
        settings = ApiSettingsConfig(**{k: v for k, v in s.api_settings.items() if v is not None},
                                     createApiMessageLogFile=True, loggingLevel="Detail",
                                     maintainAndResubmitOrdersOnReconnect=True)
        api = ApiConfig(settings=settings)
        if s.bypass is not None:
            api.precautions.CopyFrom(ApiPrecautionsConfig(bypassOrderPrecautions=s.bypass))
        conn.push(frame(IN.CONFIG_RESPONSE, ConfigResponse(reqId=req.reqId, api=api)))

    # ------------------------------------------------------------------ orders
    @staticmethod
    def place(s: FakeTltTws, conn: FakeConnection, req) -> None:
        ref = req.order.orderRef.split(":", 1)[-1]
        parent = s.orders.get(req.order.parentId) if req.order.parentId else None
        pref = parent.order.orderRef.split(":", 1)[-1] if parent is not None else ""
        auto = s.autofill
        if ref in s.no_fill_refs or pref in s.no_fill_refs:  # a child transmits its parent
            s.autofill = False
        try:
            FakeOrderTws.place(s, conn, req)
        finally:
            s.autofill = auto

    @staticmethod
    def cancel(s: FakeTltTws, conn: FakeConnection, req) -> None:
        oid = req.orderId
        fo = s.orders.get(oid)
        if fo is None:
            s.cancels.append((oid, f"unknown: {s.unknown_cancel_answer}"))
            if s.unknown_cancel_answer == "10147":
                conn.push(error_frame(oid, 10147, TEXT_10147.format(oid)))
            return
        if fo.status in TERMINAL or fo.rejected:
            s.cancels.append((oid, f"ended: {s.ended_cancel_answer}"))
            if s.relist_ended:
                s._relist.add(oid)
            if s.ended_cancel_answer == "161":
                conn.push(error_frame(oid, 161, TEXT_161))
            elif s.ended_cancel_answer == "10147":
                conn.push(error_frame(oid, 10147, TEXT_10147.format(oid)))
            return
        s.cancels.append((oid, "cancelled"))
        fo.hidden = False
        s._set(fo, "Cancelled")
        conn.push(error_frame(oid, ORDER_CANCELLED_CODE, "Order Canceled - reason:"))
        conn.push(s._status(fo))
        kids = [c for c in s.children(fo.order_id) if c.status not in TERMINAL]
        if s.child_on_parent_cancel == "cancel":
            for c in kids:
                s._set(c, "Cancelled")
                conn.push(error_frame(c.order_id, ORDER_CANCELLED_CODE, "Order Canceled - reason:"))
                conn.push(s._status(c))
        elif s.child_on_parent_cancel == "late":
            def later() -> None:
                for c in kids:
                    if c.status not in TERMINAL:
                        s._set(c, "Cancelled")
                        s.push(s._status(c))
            threading.Timer(s.child_cancel_delay, later).start()

    @staticmethod
    def all_open_orders(s: FakeTltTws, conn: FakeConnection, req) -> None:
        for oid in sorted(s._relist):  # the ended order listed ONCE more as working
            fo = s.orders[oid]
            ghost = FakeOrder(order_id=fo.order_id, client_id=fo.client_id, perm_id=fo.perm_id,
                              contract=fo.contract, order=fo.order, transmit_present=True,
                              held=False, status="PreSubmitted")
            conn.push(s._open(ghost))
            conn.push(s._status(ghost))
        s._relist.clear()
        FakeOrderTws.all_open_orders(s, conn, req)

    @staticmethod
    def completed_handler(s: FakeTltTws, conn: FakeConnection, req) -> None:
        for fo in s.orders.values():
            if fo.status not in TERMINAL:
                continue
            if fo.client_id == 0 and req.apiOnly and not s.manual_in_api_only:
                continue
            conn.push(frame(IN.COMPLETED_ORDER, CompletedOrder(
                contract=fo.contract, order=s._order_of(fo),
                orderState=OrderState(status=fo.status, completedTime=fo.completed_at,
                                      completedStatus=fo.rejected or fo.status))))
        conn.push(frame(IN.COMPLETED_ORDERS_END, CompletedOrdersEnd()))

    # ------------------------------------------------------------------ scripted events
    def by_ref(self, ref: str) -> FakeOrder:
        return max((o for o in self.orders.values() if o.order.orderRef.endswith(":" + ref)),
                   key=lambda o: o.order_id)

    def place_by_hand(self, price: float) -> FakeOrder:
        """The owner places BUY 1 TLT LMT in TWS: another client (0), no API order id."""
        o = OrderProto(action="BUY", totalQuantity="1", orderType="LMT", lmtPrice=price,
                       tif="DAY", orderRef="")
        fo = FakeOrder(order_id=0, client_id=0, perm_id=next(self._perm), contract=ContractProto(
            conId=TLT_CON_ID, symbol="TLT", secType="STK", currency="USD", exchange="SMART"),
            order=o, transmit_present=True, held=False, status="Submitted")
        self.orders[MANUAL_KEY] = fo
        return fo

    def cancel_by_hand(self) -> None:
        fo = self.orders[MANUAL_KEY]
        self._set(fo, "Cancelled")

    def fire(self, ref: str, price: float | None = None) -> None:
        """The stop ``ref`` triggers and fills (a print at or under its level)."""
        fo = self.by_ref(ref)
        self.fill(fo.order_id, 1, price if price is not None else fo.order.auxPrice)

    def tlt(self) -> Decimal:
        return sum((Decimal(q) for _, _, con, q in self.positions if con == TLT_CON_ID),
                   Decimal(0))

    def working_ids(self) -> list[int]:
        return [o.order_id for o in self.orders.values() if o.working]
