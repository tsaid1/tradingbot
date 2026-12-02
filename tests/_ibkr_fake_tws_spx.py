"""paper-test-3 side of the scripted fake TWS: SPY orders with price conditions on the SPX index.
Requires the real ``ibapi`` (imported after importorskip). Test-only synthetic data: the contract
ids, prices and accounts are invented.

On top of ``FakeOrderTws``: the SPY stock (primary ARCA) and the SPX index (IND, CBOE) answer
contract lookups by symbol; quote requests answer by contract (the index: a LAST and its own
timestamp, no bid or ask); open index streams receive every new index print (``set_index``).
An order carrying price conditions is held (PreSubmitted) until an index PRINT (``set_index``)
meets its condition while its parent (if any) has filled; then it is released (Submitted) and, a
market order, filled at the touch. Conditions are judged only at a print, never at the
placement or amendment itself (``ticker`` prints in the background). When a child fills, the broker cancels its one-cancels-all
siblings (``oca_broker_cancels``). Amendments replace the conditions. Every open-order echo is
the order exactly as received unless ``echo_edit`` changes it (a broker that echoes something
else). The answers nobody has seen from the real TWS yet (a cancel of a filled entry; a cancel
racing the entry's fill) are knobs whose defaults are ASSUMPTIONS (``filled_entry_cancel``,
``entry_cancel_race``). Every order and execution is kept across a reconnect. Knobs below.
"""
from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from _ibkr_fake_tws import FakeConnection, error_frame, frame
from _ibkr_fake_tws_orders import TERMINAL, FakeOrder, FakeOrderTws, all_day_hours, core_ref
from ibapi.message import IN
from ibapi.protobuf.CommissionAndFeesReport_pb2 import CommissionAndFeesReport
from ibapi.protobuf.Contract_pb2 import Contract as ContractProto
from ibapi.protobuf.ContractData_pb2 import ContractData
from ibapi.protobuf.ContractDataEnd_pb2 import ContractDataEnd
from ibapi.protobuf.ContractDetails_pb2 import ContractDetails as ContractDetailsProto
from ibapi.protobuf.Execution_pb2 import Execution
from ibapi.protobuf.ExecutionDetails_pb2 import ExecutionDetails
from ibapi.protobuf.MarketDataType_pb2 import MarketDataType
from ibapi.protobuf.Order_pb2 import Order as OrderProto
from ibapi.protobuf.TickPrice_pb2 import TickPrice
from ibapi.protobuf.TickString_pb2 import TickString

SPY_CON_ID = 9100001  # invented
SPX_CON_ID = 9100002  # invented


def met(order: OrderProto, index_last: float) -> bool:
    """Every condition of ``order`` holds at ``index_last`` (isMore: >=, else <=)."""
    if not len(order.conditions):
        return True
    return all((index_last >= c.price) if c.isMore else (index_last <= c.price)
               for c in order.conditions)


class FakeSpxTws(FakeOrderTws):
    def __init__(self) -> None:
        super().__init__()
        self.positions = []
        self.bid, self.ask, self.last = 680.10, 680.12, 680.11
        self.index_last = 6800.25
        # --- knobs ---
        self.index_matches = 1  # how many SPX contracts a lookup returns (0, 1, 2)
        self.index_market_data_type = 1
        self.index_timestamp = True  # the index's LAST comes with its own timestamp (tick 45)
        self.index_timestamp_age = 0  # seconds the index timestamp lags the fake's clock
        self.spy_market_data_type = 1
        self.release_on_condition = True  # a met condition releases its order
        self.oca_broker_cancels = True  # a filled child's one-cancels-all siblings are cancelled
        self.oca_cancel_silent = False  # ... but no message about it reaches the client
        self.cancel_children_with_parent = True  # a parent's cancel also cancels its children
        self.echo_edit = None  # callable(order_id, OrderProto): change what the broker echoes
        self.fill_price_offset = 0.0  # a market SELL fills at bid + this
        self.on_release = None  # callable(FakeOrder): instead of filling a released order
        # --- two answers nobody has seen from the real TWS yet (paper-test-3's C10a and C10b);
        # the defaults are ASSUMPTIONS (docs/IBKR_PAPER_ORDERS.md says so) ---
        # a cancel of a FILLED entry (C10a): "refuse" (161, nothing touched: the default),
        # "silent" (no answer at all), "cancel_stop" (its stop exit cancelled, then 161),
        # "cancel_children" (both exits cancelled, then 161), "refuse_later" (161 held back until
        # ``release_held``)
        self.filled_entry_cancel = "refuse"
        # a cancel of a WORKING, unfilled entry (C10b): None (confirmed with 202 + Cancelled, its
        # children with it per ``cancel_children_with_parent``: the default); "fill_wins" (the
        # entry fills first, then the cancel is refused, 161); "cancel_then_fill" (the cancel
        # confirmed as by default, then the entry's fill reported at once); "cancel_then_fill_later"
        # (the same, the fill held back until ``release_held``)
        self.entry_cancel_race = None
        self.held: list = []  # answers held back by a knob above
        self.index_streams: set[int] = set()
        self.on.update({
            "REQ_CONTRACT_DATA": FakeSpxTws.contract_handler,
            "REQ_MKT_DATA": FakeSpxTws.quote_handler,
            "CANCEL_MKT_DATA": FakeSpxTws.cancel_mkt,
            "PLACE_ORDER": FakeSpxTws.place,
            "CANCEL_ORDER": FakeSpxTws.cancel,
        })

    # ------------------------------------------------------------------ contracts and quotes
    @staticmethod
    def contract_handler(s: FakeSpxTws, conn: FakeConnection, req) -> None:
        sym = req.contract.symbol
        rows = []
        if sym == "SPX":
            for n in range(s.index_matches):
                rows.append((ContractProto(conId=SPX_CON_ID + n * 10, symbol="SPX", secType="IND",
                                           exchange="CBOE", currency="USD", localSymbol="SPX"),
                             ContractDetailsProto(minTick="0.01", timeZoneId="US/Central",
                                                  longName="S&P 500 Stock Index",
                                                  tradingHours=s.liquid_hours,
                                                  liquidHours=s.liquid_hours)))
        elif sym == "SPY":
            rows.append((ContractProto(conId=SPY_CON_ID, symbol="SPY", secType="STK",
                                       exchange="SMART", primaryExch="ARCA", currency="USD",
                                       localSymbol="SPY", tradingClass="SPY"),
                         ContractDetailsProto(minTick="0.01", timeZoneId="US/Eastern",
                                              longName="SPDR S&P 500 ETF TRUST",
                                              tradingHours=s.liquid_hours,
                                              liquidHours=s.liquid_hours)))
        for c, d in rows:
            conn.push(frame(IN.CONTRACT_DATA, ContractData(reqId=req.reqId, contract=c,
                                                           contractDetails=d)))
        conn.push(frame(IN.CONTRACT_DATA_END, ContractDataEnd(reqId=req.reqId)))

    def _index_ticks(self, rid: int) -> list[bytes]:
        live = self.index_market_data_type == 1
        out = [frame(IN.TICK_PRICE, TickPrice(reqId=rid, tickType=4 if live else 68,
                                              price=self.index_last, size="0", attrMask=0))]
        if self.index_timestamp:
            stamp = int(datetime.now(UTC).timestamp()) - self.index_timestamp_age
            out.append(frame(IN.TICK_STRING, TickString(reqId=rid, tickType=45 if live else 88,
                                                         value=str(stamp))))
        return out

    @staticmethod
    def quote_handler(s: FakeSpxTws, conn: FakeConnection, req) -> None:
        rid = req.reqId
        if req.contract.symbol == "SPX" or req.contract.conId == SPX_CON_ID:
            conn.push(frame(IN.MARKET_DATA_TYPE, MarketDataType(
                reqId=rid, marketDataType=s.index_market_data_type)))
            for raw in s._index_ticks(rid):
                conn.push(raw)
            s.index_streams.add(rid)
            return
        s.market_data_type = s.spy_market_data_type
        FakeOrderTws.quote_handler(s, conn, req)

    @staticmethod
    def cancel_mkt(s: FakeSpxTws, conn: FakeConnection, req) -> None:
        s.index_streams.discard(req.reqId)

    def set_index(self, value: float) -> None:
        """A new index print: pushed to every open index stream, then every held condition is
        judged against it."""
        self.index_last = value
        for rid in sorted(self.index_streams):
            for raw in self._index_ticks(rid):
                self.push(raw)
        self.evaluate_conditions()

    # ------------------------------------------------------------------ orders
    def _order_of(self, fo: FakeOrder, account: str | None = None) -> OrderProto:
        o = super()._order_of(fo, account)
        if self.echo_edit is not None:
            self.echo_edit(fo.order_id, o)
        return o

    def _parent_filled(self, fo: FakeOrder) -> bool:
        pid = fo.order.parentId
        return not pid or (pid in self.orders and self.orders[pid].status == "Filled")

    def _initial_status(self, fo: FakeOrder) -> str:
        """Held (PreSubmitted) while its parent is working or while it carries a condition (a
        met condition releases it at once, in ``evaluate_conditions``)."""
        if not self._parent_filled(fo) or len(fo.order.conditions):
            return "PreSubmitted"
        return "Submitted"

    @staticmethod
    def place(s: FakeSpxTws, conn: FakeConnection, req) -> None:
        oid, o = req.orderId, req.order
        if s.reject_all is not None:
            conn.push(error_frame(oid, *s.reject_all))
            return
        existing = s.orders.get(oid)
        if existing is not None:  # an amendment under the same id
            if s.modify_error is not None:
                conn.push(error_frame(oid, *s.modify_error))
                return
            if existing.status in TERMINAL:
                conn.push(error_frame(oid, 104, "Cannot modify a filled order."))
                return
            for name in ("totalQuantity", "lmtPrice", "auxPrice"):
                if o.HasField(name):
                    setattr(existing.order, name, getattr(o, name))
            del existing.order.conditions[:]
            existing.order.conditions.extend(o.conditions)
            if not s.ack_lost:
                s.announce(existing)
            return
        transmit = o.transmit if o.HasField("transmit") else True
        fo = FakeOrder(order_id=oid, client_id=s.client_id or 0, perm_id=next(s._perm),
                       contract=req.contract, order=o, transmit_present=o.HasField("transmit"))
        fo.hidden = s.invisible
        s.orders[oid] = fo
        s.next_order_id = max(s.next_order_id, oid + 1)
        if not transmit:
            return
        parent = s.orders.get(o.parentId) if o.parentId else None
        group = [parent] if parent is not None and parent.held else []
        root = parent.order_id if parent is not None else oid
        group += [c for c in s.children(root) if c.held]
        if fo not in group:
            group.append(fo)
        for g in group:
            g.held = False
            s._set(g, s._initial_status(g))
            if core_ref(g.order.orderRef) in s.reject_refs:
                code, msg = s.reject_refs[core_ref(g.order.orderRef)]
                g.rejected = f"{code} {msg}"
                s._set(g, "Cancelled")
                if not s.ack_lost:
                    conn.push(error_frame(g.order_id, code, msg))
                continue
            if not s.ack_lost and not g.hidden:
                s.announce(g)
        for g in group:
            if (s.autofill and g.working and g.order.orderType == "LMT"
                    and g.status == "Submitted"
                    and ((g.order.action == "BUY" and g.order.lmtPrice >= s.ask)
                         or (g.order.action == "SELL" and g.order.lmtPrice <= s.bid))):
                s.fill(g.order_id, g.order.totalQuantity,
                       s.ask if g.order.action == "BUY" else s.bid)

    def evaluate_conditions(self) -> None:
        """Release every held conditional order whose parent has filled (or that has none) and
        whose condition the current index print meets."""
        if not self.release_on_condition:
            return
        for fo in list(self.orders.values()):
            if (not fo.working or not len(fo.order.conditions) or fo.status != "PreSubmitted"
                    or not self._parent_filled(fo) or not met(fo.order, self.index_last)):
                continue
            self._set(fo, "Submitted")
            self.push(self._status(fo))
            if self.on_release is not None:
                self.on_release(fo)
                continue
            if fo.order.orderType == "MKT":
                px = (self.bid + self.fill_price_offset if fo.order.action == "SELL"
                      else self.ask)
                self.fill(fo.order_id, fo.order.totalQuantity, px)

    @staticmethod
    def cancel(s: FakeSpxTws, conn: FakeConnection, req) -> None:
        fo = s.orders.get(req.orderId)
        if fo is None:
            conn.push(error_frame(req.orderId, 10147,
                                  f"OrderId {req.orderId} that needs to be cancelled is not found."))
            return
        entry = not fo.order.parentId and bool(s.children(fo.order_id))
        if entry and fo.status == "Filled" and s.filled_entry_cancel != "refuse":
            s._cancel_filled_entry(conn, fo)
            return
        if entry and fo.working and s.entry_cancel_race is not None:
            s._cancel_racing_entry(conn, fo)
            return
        if fo.status in TERMINAL or fo.rejected:
            conn.push(error_frame(req.orderId, 161, "Cancel attempted when order is not in a "
                                                    "cancellable state."))
            return
        kids = ([c for c in s.children(fo.order_id) if c.status not in TERMINAL]
                if s.cancel_children_with_parent else [])
        for target in [fo, *kids]:
            target.hidden = False
            s._set(target, "Cancelled")
            conn.push(error_frame(target.order_id, 202, "Order Canceled - reason:"))
            conn.push(s._status(target))

    _REFUSED = "Cancel attempted when order is not in a cancellable state."

    def _cancel_filled_entry(self, conn: FakeConnection, fo: FakeOrder) -> None:
        """C10a: the answers ``filled_entry_cancel`` names other than the default refusal."""
        mode, refuse = self.filled_entry_cancel, error_frame(fo.order_id, 161, self._REFUSED)
        if mode == "silent":
            return
        if mode == "refuse_later":
            self.held.append(lambda: conn.push(refuse))
            return
        kids = [c for c in self.children(fo.order_id) if c.working]
        if mode == "cancel_stop":
            kids = [c for c in kids if not c.order.conditions[0].isMore]
        for c in kids:
            self._set(c, "Cancelled")
            conn.push(error_frame(c.order_id, 202, "Order Canceled - reason:"))
            conn.push(self._status(c))
        conn.push(refuse)

    def _cancel_racing_entry(self, conn: FakeConnection, fo: FakeOrder) -> None:
        """C10b: the entry's fill and its cancel overlap, in the order ``entry_cancel_race``
        names."""
        mode = self.entry_cancel_race
        if mode == "fill_wins":
            self.fill(fo.order_id, 1, fo.order.lmtPrice)  # the children become active
            conn.push(error_frame(fo.order_id, 161, self._REFUSED))
            return
        kids = ([c for c in self.children(fo.order_id) if c.status not in TERMINAL]
                if self.cancel_children_with_parent else [])
        for target in [fo, *kids]:
            self._set(target, "Cancelled")
            conn.push(error_frame(target.order_id, 202, "Order Canceled - reason:"))
            conn.push(self._status(target))

        def late_fill() -> None:
            self.fill(fo.order_id, 1, fo.order.lmtPrice)

        if mode == "cancel_then_fill":
            late_fill()
        else:
            self.held.append(late_fill)

    def release_held(self) -> None:
        """Send the answers held back by ``filled_entry_cancel`` / ``entry_cancel_race``."""
        held, self.held = self.held, []
        for f in held:
            f()

    def fill(self, order_id: int, qty: str | int = 1, price: float | None = None) -> str:
        fo = self.orders[order_id]
        q = Decimal(str(qty))
        px = price if price is not None else (fo.order.lmtPrice or fo.order.auxPrice or self.bid)
        fo.avg = float((Decimal(str(fo.avg)) * fo.filled + Decimal(str(px)) * q)
                       / (fo.filled + q))
        fo.filled += q
        exec_id = f"0000e1a2.{next(self._exec_n):08x}.01.01"
        when = datetime.now(UTC).astimezone(self._et).strftime("%Y%m%d %H:%M:%S") + " US/Eastern"
        ex = Execution(orderId=fo.order_id, clientId=fo.client_id, execId=exec_id, time=when,
                       acctNumber=self.order_account, exchange="ARCA",
                       side="BOT" if fo.order.action == "BUY" else "SLD", shares=str(q),
                       price=px, permId=fo.perm_id, cumQty=str(fo.filled), avgPrice=fo.avg,
                       orderRef=fo.order.orderRef)
        self.execs.append((fo.contract, ex))
        self._set(fo, "Filled" if fo.remaining == 0 else "Submitted")
        self._move_position(fo.contract, (1 if fo.order.action == "BUY" else -1) * q)
        self.push(frame(IN.EXECUTION_DATA, ExecutionDetails(reqId=-1, contract=fo.contract,
                                                            execution=ex)))
        self.push(frame(IN.COMMISSION_AND_FEES_REPORT, CommissionAndFeesReport(
            execId=exec_id, commissionAndFees=1.0, currency="USD")))
        self.push(self._status(fo))
        if fo.status == "Filled":
            if not fo.order.parentId:  # an entry filled: its children become active or wait
                for c in self.children(fo.order_id):
                    if c.working:
                        self._set(c, "PreSubmitted" if len(c.order.conditions) else "Submitted")
                        self.push(self._status(c))
            elif self.oca_broker_cancels:  # a child filled: its one-cancels-all siblings go
                for c in self.siblings(fo):
                    self._set(c, "Cancelled")
                    if not self.oca_cancel_silent:
                        self.push(self._status(c))
        return exec_id

    def siblings(self, fo: FakeOrder) -> list[FakeOrder]:
        g = fo.order.ocaGroup
        return [c for c in self.orders.values() if c is not fo and c.working
                and ((g and c.order.ocaGroup == g)
                     or (not g and c.order.parentId == fo.order.parentId))]

    @property
    def _et(self):
        from _ibkr_fake_tws_orders import ET
        return ET


def ticker(tws: FakeSpxTws, *, every: float = 0.1, step: float = 0.0, seconds: float = 30.0):
    """Index prints in the background (as the real index prints about every second): the same
    last (or ``step`` higher each time) every ``every`` seconds, for at most ``seconds``. Returns
    the thread; ``tws.ticking = False`` stops it."""
    import threading
    import time

    tws.ticking = True

    def run():
        deadline = time.monotonic() + seconds
        while tws.ticking and time.monotonic() < deadline:
            time.sleep(every)
            if tws.connections and tws.conn.isConnected():
                tws.set_index(round(tws.index_last + step, 2))

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


def spx_tws(monkeypatch, *, server_version: int = 226, now: datetime | None = None) -> FakeSpxTws:
    """A FakeSpxTws installed as the SDK's connection (no socket)."""
    import socket

    import ibapi.client

    def no_network(*args, **kwargs):
        raise AssertionError("network access attempted in an offline test")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket.socket, "connect_ex", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    server = FakeSpxTws()
    server.server_version = server_version
    server.liquid_hours = all_day_hours(now)
    monkeypatch.setattr(ibapi.client, "Connection", server.connection_factory)
    return server
