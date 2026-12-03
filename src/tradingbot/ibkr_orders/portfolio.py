"""paper-portfolio-1 (DECIDED 80; NOT authorized to run): the campaign journal and the rules that
replace the three removed caps (SDK-free).

THE CAMPAIGN JOURNAL (``PortfolioJournal``) is the experiment's submission journal
(``counter.journal_paths``), kept for the WHOLE campaign: across restarts and across days. It is the
same hash-chained, head-anchored, ``flock``-ed file as every other experiment's (``counter.py``), with
four record types instead of one:

* the header (line 0), created ONCE by the owner (``init_portfolio_journal``, offline), carries the
  campaign's balance as the owner approved it (``campaign_balance``, ``balance_currency``);
* ``submission``: every placeOrder, exactly as in ``counter.py`` (written and fsync'd BEFORE the
  frame). There is NO cap on their number in this mode (``record`` never raises ``CapReached``);
* ``contract``: a contract CONFIRMED at the broker before its first order (resolved by the session
  to exactly one contract id): symbol, type, currency, primary exchange, contract id, tick. A later
  start that resolves another id for the same symbol is refused (``ContractChanged``);
* ``fill``: every execution of the experiment the session has seen (its id, order id, contract id,
  side and quantity; no price), so the position the experiment's own fills imply survives the day
  (the broker reports today's executions only);
* ``start``: one line per session start (the positions read and the position the journal implies,
  per contract id, and the code of the balance check made at the start, never the amount):
  evidence of every restart and reconnect.

What bounds its growth: the runaway stop (``PortfolioRules.runaway_per_day`` submissions in any 24
hours), one ``contract`` line per contract, one ``fill`` line per execution, one ``start`` line per
session start. How its integrity is checked at each start: the whole chain is verified (every line's
sequence, previous hash and own hash; the head anchor; the header's experiment, masked account and
caps digest), every record's fields and types, one ``contract`` line per symbol and one ``fill`` line
per execution id; anything else makes the count unknown and nothing can be placed (cancels stay
possible), exactly as for every other experiment.
"""
from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import ROUND_FLOOR, Decimal, InvalidOperation

from tradingbot.ibkr_orders.caps import ExperimentCaps, PortfolioRules
from tradingbot.ibkr_orders.counter import (
    _SUBMISSION_FIELDS,
    GENESIS,
    JOURNAL_VERSION,
    CounterCorrupt,
    CounterError,
    JournalExists,
    SubmissionCounter,
    _canonical,
    _check_dir,
    _fsync_dir,
    _seal,
    _write_head,
    caps_digest,
    journal_paths,
)

_CONTRACT_FIELDS = {"seq": int, "type": str, "experiment": str, "symbol": str, "sec_type": str,
                    "currency": str, "primary_exchange": str, "con_id": int, "min_tick": str,
                    "at": str, "prev": str, "hash": str}
_FILL_FIELDS = {"seq": int, "type": str, "experiment": str, "exec_id": str, "order_id": int,
                "con_id": int, "side": str, "shares": str, "time": str, "at": str, "prev": str,
                "hash": str}
_START_FIELDS = {"seq": int, "type": str, "experiment": str, "positions": dict, "implied": dict,
                 "balance_check": str, "at": str, "prev": str, "hash": str}
# PF3 (DECIDED 94): the owner's allocation of a sale by hand (a broker-reported execution that is
# not the experiment's own) to one idea, as the execution core applied it; once per (execution, idea).
_ALLOCATION_FIELDS = {"seq": int, "type": str, "experiment": str, "exec_id": str, "idea_id": str,
                      "con_id": int, "side": str, "shares": str, "request_id": str, "at": str,
                      "prev": str, "hash": str}
_FIELDS = {"submission": _SUBMISSION_FIELDS, "contract": _CONTRACT_FIELDS, "fill": _FILL_FIELDS,
           "start": _START_FIELDS, "allocation": _ALLOCATION_FIELDS}

# The refusal codes of this mode's rules (the guard's own are in guard.RefusalReason).
BALANCE_UNKNOWN = "PORTFOLIO_BALANCE_UNKNOWN"
BALANCE_OUT_OF_TOLERANCE = "PORTFOLIO_BALANCE_OUT_OF_TOLERANCE"
SIZE_ZERO = "PORTFOLIO_SIZE_ZERO"
RISK_UNDEFINED = "PORTFOLIO_RISK_UNDEFINED"
RUNAWAY = "PORTFOLIO_RUNAWAY_HALT"


class ContractChanged(CounterError):
    """The broker resolved another contract id for a symbol the journal already confirmed."""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def init_portfolio_journal(state_dir, caps: ExperimentCaps, masked_account: str,
                           campaign_balance: Decimal) -> os.PathLike:
    """Create paper-portfolio-1's campaign journal ONCE (offline: no socket): ``counter``'s header
    plus the campaign's balance the owner approved (a positive number of ``balance_currency``).
    Refuses an experiment without portfolio rules, a balance that is not positive, and a journal
    that already exists."""
    rules = caps.portfolio
    if rules is None:
        raise CounterError(f"{caps.name} is not a portfolio experiment")
    try:
        balance = Decimal(str(campaign_balance))
    except InvalidOperation:
        raise CounterError(f"campaign balance {campaign_balance!r} is not a number") from None
    if not balance.is_finite() or balance <= 0:
        raise CounterError("the campaign balance must be a positive number")
    path, head = journal_paths(state_dir, caps.name)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    _check_dir(path.parent)
    if os.path.lexists(head):
        raise JournalExists(f"{head} already exists; a journal is created once per experiment")
    header = _seal({"seq": 0, "type": "header", "version": JOURNAL_VERSION,
                    "experiment": caps.name, "account_masked": masked_account,
                    "created_at": _now(), "caps_digest": caps_digest(caps),
                    "campaign_balance": str(balance), "balance_currency": rules.balance_currency,
                    "prev": GENESIS})
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                     0o600)
    except FileExistsError:
        raise JournalExists(f"{path} already exists; a journal is created once per experiment"
                            ) from None
    try:
        os.write(fd, _canonical(header) + b"\n")
        os.fsync(fd)
    finally:
        os.close(fd)
    _fsync_dir(path.parent)
    _write_head(head, 0, header["hash"])
    return path


class PortfolioJournal(SubmissionCounter):
    """``SubmissionCounter`` for paper-portfolio-1: the campaign journal (module doc). ``used`` is
    the number of submission lines; nothing caps it. Not thread-safe by itself: the order session
    calls it under its own lock."""

    def __init__(self, state_dir, caps: ExperimentCaps, masked_account: str) -> None:
        if caps.portfolio is None:
            raise CounterError(f"{caps.name} is not a portfolio experiment")
        super().__init__(state_dir, caps, masked_account)
        self.rules = caps.portfolio
        self._seq = 0
        self._contracts: dict[str, dict] = {}
        self._fills: dict[str, dict] = {}
        self._starts: list[dict] = []
        self._allocations: dict[tuple[str, str], dict] = {}

    # ------------------------------------------------------------------ reading
    def _parse(self, fd: int) -> None:
        size = os.fstat(fd).st_size
        raw = os.pread(fd, size, 0) if size else b""
        if not raw.endswith(b"\n"):
            raise CounterCorrupt(f"{self.path}: empty or last line torn; the count is unknown")
        prev, recs = GENESIS, []
        entries, contracts, fills, starts, max_id = [], {}, {}, [], 0
        allocations: dict[tuple[str, str], dict] = {}
        for n, line in enumerate(raw.splitlines()):
            try:
                rec = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                raise self._bad(n, "not JSON") from None
            if not isinstance(rec, dict) or rec.get("seq") != n or rec.get("prev") != prev:
                raise self._bad(n, "sequence or chain broken")
            body = {k: v for k, v in rec.items() if k != "hash"}
            if rec.get("hash") != hashlib.sha256(_canonical(body)).hexdigest():
                raise self._bad(n, "hash does not match")
            if n == 0:
                if (rec.get("type") != "header" or rec.get("version") != JOURNAL_VERSION
                        or rec.get("experiment") != self.experiment
                        or rec.get("account_masked") != self._account
                        or rec.get("caps_digest") != self._digest
                        or rec.get("balance_currency") != self.rules.balance_currency
                        or _positive(rec.get("campaign_balance")) is None):
                    raise self._bad(0, "header does not match this experiment, account, caps and "
                                       "campaign balance")
                self.header = rec
            else:
                kind = rec.get("type")
                fields = _FIELDS.get(kind)
                if (fields is None or set(rec) != set(fields)
                        or rec["experiment"] != self.experiment
                        or not all(isinstance(rec[k], t) and not isinstance(rec[k], bool)
                                   for k, t in fields.items())):
                    raise self._bad(n, "not a record of this journal")
                if kind == "submission":
                    entries.append(rec)
                    max_id = max(max_id, rec["order_id"])
                elif kind == "contract":
                    if rec["symbol"] in contracts or rec["con_id"] <= 0:
                        raise self._bad(n, "a second contract line for one symbol")
                    contracts[rec["symbol"]] = rec
                elif kind == "fill":
                    if rec["exec_id"] in fills or rec["side"] not in ("BUY", "SELL") \
                            or _positive(rec["shares"]) is None:
                        raise self._bad(n, "a repeated or malformed fill")
                    fills[rec["exec_id"]] = rec
                elif kind == "allocation":
                    pair = (rec["exec_id"], rec["idea_id"])
                    if pair in allocations or rec["side"] != "SELL" \
                            or _positive(rec["shares"]) is None or rec["exec_id"] in fills:
                        raise self._bad(n, "a repeated or malformed allocation")
                    allocations[pair] = rec
                else:
                    starts.append(rec)
            recs.append(rec)
            prev = rec["hash"]
        last_seq = len(recs) - 1
        try:
            anchor = json.loads(self.head.read_bytes())
        except (OSError, ValueError):
            raise CounterCorrupt(f"{self.head} missing or unreadable; the count is unknown"
                                 ) from None
        a_seq = anchor.get("seq") if isinstance(anchor, dict) else None
        if (not isinstance(a_seq, int) or a_seq not in (last_seq, last_seq - 1) or a_seq < 0
                or recs[a_seq]["hash"] != anchor.get("hash")):
            raise CounterCorrupt(f"{self.path}: does not reach the head anchor (seq {a_seq}, "
                                 f"journal {last_seq}): truncated or replaced; the count is "
                                 "unknown")
        self._entries, self._max_order_id = entries, max_id
        self._contracts, self._fills, self._starts = contracts, fills, starts
        self._allocations = allocations
        self._used, self._seq, self._last_hash = len(entries), last_seq, prev

    @property
    def campaign_balance(self) -> Decimal | None:
        return None if self.header is None else _positive(self.header.get("campaign_balance"))

    @property
    def contracts(self) -> dict[str, dict]:
        return dict(self._contracts)

    @property
    def fills(self) -> tuple[dict, ...]:
        return tuple(self._fills.values())

    @property
    def starts(self) -> tuple[dict, ...]:
        return tuple(self._starts)

    @property
    def allocations(self) -> tuple[dict, ...]:
        return tuple(self._allocations.values())

    def confirmed_con_ids(self) -> frozenset[int]:
        return frozenset(r["con_id"] for r in self._contracts.values())

    # ------------------------------------------------------------------ writing
    def _append(self, body: dict) -> dict:
        if self._fd is None or self._used is None:
            raise CounterError("counter is not open")
        n = self._seq + 1
        rec = _seal({**body, "seq": n, "experiment": self.experiment, "prev": self._last_hash})
        line = _canonical(rec) + b"\n"
        written = os.write(self._fd, line)
        if written != len(line):
            self._used = None  # torn: unknown from now on
            raise CounterCorrupt("short write to the campaign journal")
        os.fsync(self._fd)
        self._seq, self._last_hash = n, rec["hash"]
        _write_head(self.head, n, rec["hash"])
        return rec

    def record(self, *, order_id: int, order_ref: str, kind: str, action: str,
               quantity: Decimal, order_type: str, limit_price: Decimal | None,
               stop_price: Decimal | None, parent_id: int) -> int:
        """Append and fsync one submission BEFORE it is sent (no cap in this mode)."""
        rec = self._append({
            "type": "submission", "order_id": int(order_id), "parent_id": int(parent_id),
            "order_ref": order_ref, "kind": kind, "action": action, "quantity": str(quantity),
            "order_type": order_type,
            "limit_price": None if limit_price is None else str(limit_price),
            "stop_price": None if stop_price is None else str(stop_price), "at": _now()})
        self._used += 1
        self._entries.append(rec)
        self._max_order_id = max(self._max_order_id, int(order_id))
        return self._used

    def confirm_contract(self, *, symbol: str, sec_type: str, currency: str,
                         primary_exchange: str, con_id: int, min_tick: Decimal) -> str:
        """The contract the session resolved (exactly one match) for ``symbol``: recorded the first
        time ("RECORDED"); after that it must be the same id ("CONFIRMED"), else
        ``ContractChanged``."""
        known = self._contracts.get(symbol)
        if known is not None:
            if (known["con_id"], known["sec_type"], known["currency"]) != (
                    int(con_id), sec_type, currency):
                raise ContractChanged(f"{symbol}: the broker now resolves contract id {con_id}; the "
                                      f"campaign journal confirmed {known['con_id']}")
            return "CONFIRMED"
        if int(con_id) <= 0:
            raise ContractChanged(f"{symbol}: no contract id")
        rec = self._append({"type": "contract", "symbol": symbol, "sec_type": sec_type,
                            "currency": currency, "primary_exchange": primary_exchange or "",
                            "con_id": int(con_id), "min_tick": str(min_tick), "at": _now()})
        self._contracts[symbol] = rec
        return "RECORDED"

    def record_fill(self, *, exec_id: str, order_id: int, con_id: int, side: str,
                    shares: Decimal, time: str) -> bool:
        """One execution of the experiment, once (by its id). False when already journaled."""
        if not exec_id or exec_id in self._fills:
            return False
        rec = self._append({"type": "fill", "exec_id": exec_id, "order_id": int(order_id),
                            "con_id": int(con_id), "side": side, "shares": str(shares),
                            "time": time or "", "at": _now()})
        self._fills[exec_id] = rec
        return True

    def record_allocation(self, *, exec_id: str, idea_id: str, con_id: int, side: str,
                          shares: Decimal, request_id: str) -> bool:
        """The owner's allocation of a sale by hand to one idea, as the execution core applied it
        (written AFTER the core's own write). Once per (execution, idea): False when already
        written, so a repair after a crash, or the same request processed again, writes nothing."""
        pair = (exec_id, idea_id)
        if pair in self._allocations:
            return False
        if side != "SELL" or _positive(shares) is None or exec_id in self._fills:
            raise CounterError(f"allocation of {exec_id}: not a sale by hand of this contract")
        rec = self._append({"type": "allocation", "exec_id": exec_id, "idea_id": idea_id,
                            "con_id": int(con_id), "side": side, "shares": str(shares),
                            "request_id": request_id, "at": _now()})
        self._allocations[pair] = rec
        return True

    def record_start(self, *, positions: dict[int, Decimal], implied: dict[int, Decimal],
                     balance_result: str) -> None:
        rec = self._append({"type": "start",
                            "positions": {str(k): str(v) for k, v in sorted(positions.items())},
                            "implied": {str(k): str(v) for k, v in sorted(implied.items())},
                            "balance_check": balance_result, "at": _now()})
        self._starts.append(rec)


def _positive(value) -> Decimal | None:
    try:
        d = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return d if d.is_finite() and d > 0 else None


# ---------------------------------------------------------------------------- the rules
def balance_problem(rules: PortfolioRules, balance: Decimal | None,
                    campaign: Decimal | None) -> str | None:
    """Why no opening may be sent on this balance read (None: it may): unreadable, or more than
    ``balance_tolerance`` away from the campaign's balance (either way)."""
    if balance is None or not balance.is_finite() or balance <= 0:
        return f"{BALANCE_UNKNOWN}: the broker's {rules.balance_tag} in {rules.balance_currency} " \
               "could not be read"
    if campaign is None or campaign <= 0:
        return f"{BALANCE_UNKNOWN}: the campaign's balance is not recorded in its journal"
    if abs(balance - campaign) > rules.balance_tolerance * campaign:
        return (f"{BALANCE_OUT_OF_TOLERANCE}: the balance read differs from the campaign's by more "
                f"than {rules.balance_tolerance * 100}% of it")
    return None


def _floor_lot(value: Decimal, lot: int) -> int:
    if not value.is_finite() or value <= 0:
        return 0
    units = int(value.to_integral_value(rounding=ROUND_FLOOR))
    return units - units % max(lot, 1)


def size_idea(rules: PortfolioRules, *, balance: Decimal, entry: Decimal, stop: Decimal,
              multiplier: Decimal = Decimal(1), idea_held: int = 0,
              idea_avg: Decimal | None = None, contract_notional: Decimal = Decimal(0),
              gross_notional: Decimal = Decimal(0),
              other_cap: Decimal | None = None) -> tuple[int, dict[str, int]]:
    """THE ONE SIZING RULE (long; phase 1 has no short route): the largest whole number of units,
    rounded DOWN to a multiple of ``size_lot``, such that

    * the idea's entry-to-stop risk, its units already held at ``idea_avg`` included, is at most
      ``risk_fraction`` x ``balance``;
    * the idea's notional (held units at the higher of ``idea_avg`` and ``entry``, and these
      at ``entry``) is at most
      ``idea_notional_fraction`` x ``balance``;
    * the contract's long notional (``contract_notional``: what is held and working there) plus
      these is at most ``family_notional_fraction`` x ``balance``;
    * everything held (``gross_notional``) plus these is at most ``gross_fraction`` x ``balance``;
    * and, when given, ``other_cap`` (a further notional bound, e.g. the gateway policy's).

    Returns (units, every bound's own units). Zero: the idea is refused (``SIZE_ZERO``). A stop at
    or above the entry has no risk to size by (``RISK_UNDEFINED``: raises ValueError)."""
    per_unit = (entry - stop) * multiplier
    if per_unit <= 0 or entry <= 0 or balance <= 0:
        raise ValueError(f"{RISK_UNDEFINED}: the stop is not below the entry")
    unit_value = entry * multiplier
    held_risk = Decimal(idea_held) * ((idea_avg or entry) - stop) * multiplier
    # held units valued at the higher of their cost and this entry (the gateway values an
    # addition's whole idea at the entry)
    held_value = Decimal(idea_held) * max(idea_avg or entry, entry) * multiplier
    bounds = {
        "risk": _floor_lot((rules.risk_fraction * balance - max(held_risk, Decimal(0)))
                           / per_unit, rules.size_lot),
        "idea_notional": _floor_lot((rules.idea_notional_fraction * balance - held_value)
                                    / unit_value, rules.size_lot),
        "family_notional": _floor_lot((rules.family_notional_fraction * balance
                                       - contract_notional) / unit_value, rules.size_lot),
        "gross": _floor_lot((rules.gross_fraction * balance - gross_notional) / unit_value,
                            rules.size_lot),
    }
    if other_cap is not None:
        bounds["other"] = _floor_lot((other_cap - held_value) / unit_value, rules.size_lot)
    return max(min(bounds.values()), 0), bounds


FRAME_CEILING = "PORTFOLIO_FRAME_ABOVE_CEILING"


def frame_ceiling(rules: PortfolioRules, campaign_balance: Decimal) -> Decimal:
    """THE REVIEW'S C11, the hard ceiling of ONE frame at the wire: its notional (quantity times its
    own price: a limit's limit, a stop's stop) at most the GROSS limit widened by the balance
    tolerance, against the campaign's balance fixed in the journal's header at its start:
    ``gross_fraction * (1 + balance_tolerance) * campaign_balance``. The rules bound every BUY far
    below it: an opening or an addition at most ``idea_notional_fraction`` of a balance read within
    ``balance_tolerance`` of the campaign's; a SELL never exceeds what is held, and what is held was
    bought within ``family_notional_fraction`` of such a balance, so a SELL reaches it only at a
    price that many times the entry (``(1 + tol) * gross / ((1 + tol) * family)``)."""
    return rules.gross_fraction * (1 + rules.balance_tolerance) * campaign_balance


def frame_ceiling_problem(order_type: str, quantity, price, rules: PortfolioRules,
                          campaign_balance: Decimal | None) -> str | None:
    """Why ONE frame may not leave (``FRAME_CEILING``), or None (``frame_ceiling``). Fails closed:
    no campaign balance, or a quantity or price that cannot be read or is not positive."""
    if campaign_balance is None or campaign_balance <= 0:
        return f"{FRAME_CEILING}: the campaign's balance is not known, so no frame may leave"
    try:
        q, px = Decimal(str(quantity)), Decimal(str(price))
    except (InvalidOperation, TypeError, ValueError):
        return f"{FRAME_CEILING}: the frame's quantity or price cannot be read"
    if q <= 0 or px <= 0:
        return f"{FRAME_CEILING}: the frame has no positive quantity and price"
    ceiling = frame_ceiling(rules, campaign_balance)
    if q * px > ceiling:
        return (f"{FRAME_CEILING}: {order_type} for {q} at {px} is a notional of {q * px}, above "
                f"the frame's ceiling of {ceiling} (the gross limit with the balance tolerance, "
                "against the campaign's balance)")
    return None


def runaway_problem(rules: PortfolioRules, submitted_at: Sequence[str],
                    at: datetime, *, sent_monotonic: Sequence[float] = (),
                    monotonic_at: float | None = None) -> str | None:
    """THE RUNAWAY STOP (not a submission cap): one more submission at ``at`` would make more than
    ``runaway_per_minute`` in the last 60 seconds or ``runaway_per_day`` in the last 24 hours. A
    time that cannot be read counts as ``at`` (fail closed).

    THE WINDOW'S CLOCKS (the review's D4): the campaign journal's own wall times count every frame
    of every process of the campaign, as before; and the frames THIS session sent are counted
    again on the MONOTONIC clock (``sent_monotonic`` against ``monotonic_at``), which no change
    of the wall clock moves. The larger count decides: a jump of the wall clock forward cannot let
    this session's frames out of the window, and a jump back makes the journal's times future
    ones, which count (a negative age is inside the window). Across a restart or a reconnect only
    the journal's wall times remain (no monotonic time survives a process, and the broker gives no
    time per submission)."""
    minute = day = 1  # the one about to be sent
    for sent in submitted_at:
        try:
            t = datetime.fromisoformat(sent)
            age = (at - t).total_seconds()
        except (TypeError, ValueError):
            age = 0.0
        if age < 60:
            minute += 1
        if age < 86400:
            day += 1
    if monotonic_at is not None:
        mono_minute = 1 + sum(1 for t in sent_monotonic if monotonic_at - t < 60)
        mono_day = 1 + sum(1 for t in sent_monotonic if monotonic_at - t < 86400)
        minute, day = max(minute, mono_minute), max(day, mono_day)
    if minute > rules.runaway_per_minute:
        return (f"{RUNAWAY}: {minute} submissions in 60 seconds would exceed "
                f"{rules.runaway_per_minute}")
    if day > rules.runaway_per_day:
        return (f"{RUNAWAY}: {day} submissions in 24 hours would exceed "
                f"{rules.runaway_per_day}")
    return None


__all__ = ["BALANCE_OUT_OF_TOLERANCE", "BALANCE_UNKNOWN", "FRAME_CEILING", "RISK_UNDEFINED",
           "RUNAWAY", "SIZE_ZERO", "ContractChanged", "PortfolioJournal", "balance_problem",
           "frame_ceiling", "frame_ceiling_problem", "init_portfolio_journal", "runaway_problem",
           "size_idea"]
