#!/usr/bin/env python3
"""Operator actions on the runtime service's state (mock mode). None of them sends an order.

    PYTHONPATH=src python scripts/tb_operator.py --config runtime.toml init
    PYTHONPATH=src python scripts/tb_operator.py --config runtime.toml list
    PYTHONPATH=src python scripts/tb_operator.py --config runtime.toml settle TB-... NOT_AT_BROKER \\
        --note "checked TWS: no such order" --confirm "SETTLE TB-... NOT_AT_BROKER"
    PYTHONPATH=src python scripts/tb_operator.py --config runtime.toml settle TB-... FILLED \\
        --quantity 2 --price 88.42 --note "..." --confirm "SETTLE TB-... FILLED 2 @ 88.42"
    PYTHONPATH=src python scripts/tb_operator.py --config runtime.toml clear 7 LEDGER_REVERSAL ...
    PYTHONPATH=src python scripts/tb_operator.py --config runtime.toml ack 9 EXIT_WITHOUT_QUOTE ...
    PYTHONPATH=src python scripts/tb_operator.py --config runtime.toml ack-signal 3 SIGNAL_HOLD ...
    PYTHONPATH=src python scripts/tb_operator.py --config runtime.toml clear-lockout SIM-PAPER-0001 ...
    PYTHONPATH=src python scripts/tb_operator.py --config runtime.toml release TB-... \\
        --note "checked every client: no such order" \\
        --confirm "RELEASE TB-... ABSENT_AT_BROKER_ALL_CLIENTS"
    PYTHONPATH=src python scripts/tb_operator.py --config runtime.toml attribute <idea> \\
        <exec_id>=<qty>,<exec_id>=<qty> --note "..." --confirm "ATTRIBUTE <idea> <exec_id>=<qty>,..."
    PYTHONPATH=src python scripts/tb_operator.py --config runtime.toml apply
    PYTHONPATH=src python scripts/tb_operator.py --config runtime.toml history

Every action is queued (append-only) with its note and typed confirmation, then applied by the
process that holds the execution store: the running service on its next cycle, or this command at
once when the service is stopped. ``apply`` applies whatever is pending. ``init`` creates the
queue once (nothing else ever creates it); it refuses to replace a queue the execution journal
shows was in use unless ``--replace-lost`` is given. See docs/OPERATIONS.md.

Exit codes: 0 queued or applied, 3 refused, 2 bad input or config.
"""

from __future__ import annotations

import argparse
import getpass
import json
import sys
from datetime import UTC, datetime

from tradingbot.execution import operator_catalog as cat
from tradingbot.runtime import operator_actions as Q
from tradingbot.runtime.config import DEFAULT_CONFIG_PATH, ConfigError, load_config
from tradingbot.runtime.register import load_register


def _journal_request_ids(config) -> set[str]:
    """The ids of every operator request the execution journal records a result for."""
    from tradingbot.runtime.lifecycle import _ro, _rows

    with _ro(config.execution_db) as ex:
        rows = _rows(ex, "SELECT detail FROM exec_journal WHERE event LIKE 'OPERATOR_%'")
    ids = (json.loads(r["detail"]).get("request_id") for r in rows)
    return {str(i) for i in ids if i}


def _paper_problem(config, command: str) -> str | None:
    """Paper mode (paper-runtime-1) has no operator tool: refused for a paper config, and for any
    config whose state directory a paper session used (a paper-marked store), before a queue is
    created, a request is queued or anything is applied (the runtime would apply a queued
    request to the paper session's state). Reads the marker read-only. The one exception
    (DECIDED 94): a paper config whose private order config names paper-portfolio-1 may
    ``init``, ``list``, ``history`` and queue an ``attribute``, nothing else
    (``runtime.paper.operator_cli_problem``); the paper service applies the request."""
    from tradingbot.runtime.app import PAPER_MARKER
    from tradingbot.runtime.lifecycle import _ro, _rows
    from tradingbot.runtime.paper import operator_cli_problem

    if config.mode == "paper":
        return operator_cli_problem(config, command)
    with _ro(config.runtime_db) as rt:
        marked = _rows(rt, "SELECT 1 FROM kv WHERE key=?", (PAPER_MARKER,))
    if marked:
        return (f"the state_dir {config.paths.state_dir} was used by a paper session: no operator "
                "action applies to it from any mode")
    return None


def _init(config, replace_lost: bool) -> int:
    path = config.operator_db
    if path.exists():
        try:
            Q.OperatorQueue(path)
        except Q.OperatorQueueUnavailable as exc:
            print(f"refusing: {path} exists but is not a usable queue ({exc}); move it aside "
                  "after keeping a copy, then run init again", file=sys.stderr)
            return 2
        print(f"operator queue already initialised: {path}")
        return 0
    lost = _journal_request_ids(config)
    if lost and not replace_lost:
        print(f"refusing: {path} is missing but the execution journal references operator "
              "requests from it (the queue was lost). Restore it if you can; to start a new one "
              "anyway, run init --replace-lost (request ids are globally unique, so no old "
              "result can be confused with a new request)", file=sys.stderr)
        return 2
    # Review N3: the new queue records the lost requests it replaces, so the service accepts it.
    Q.OperatorQueue.initialise(path, replaces_lost=lost if replace_lost else ())
    print(f"operator queue initialised: {path}")
    return 0


def _apply_now(config) -> list[dict] | None:
    """Apply pending requests here when no service holds the execution store; None if one does."""
    from tradingbot.execution.coordinator import ExecutionCoordinator, ExecutionStoreLocked
    from tradingbot.execution.sim_broker import SimBroker
    from tradingbot.runtime.operator_apply import LOCKED_OUT, apply_pending, session_state
    from tradingbot.runtime.service import execution_config
    from tradingbot.runtime.store import RuntimeStore

    if config.mode not in ("mock", "shadow"):
        raise ConfigError("only mock mode or shadow mode may run")
    opened_at = datetime.now(UTC)  # this process opens its own broker session (review N2)
    try:
        # Both modes simulate the account; this offline apply reads no quote at all.
        broker = SimBroker(config.broker_db, account=config.simulated_account)
        coordinator = ExecutionCoordinator(
            broker, config.execution_db, config.policy, execution_config(config)
        )
    except ExecutionStoreLocked:
        return None
    try:
        store = RuntimeStore(config.runtime_db)
        return apply_pending(
            coordinator=coordinator, runtime_store=store, queue=Q.OperatorQueue(config.operator_db),
            expected_account=config.execution.expected_account, clock=lambda: datetime.now(UTC),
            locked_out=session_state(store)["state"] == LOCKED_OUT,
            require_full_reconnect=config.service.lockout_clear_requires_full_reconnect,
            session_opened_at=opened_at,
        )
    finally:
        coordinator.close()


def _print_list(config) -> None:
    reg = load_register(config)
    print(json.dumps({k: reg[k] for k in ("halted", "session", "heartbeat_age_seconds",
                                          "unresolved_intents", "open", "alerts_open")},
                     indent=2, default=str))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
    parser.add_argument("--operator", default=None, help="your name (default: the login name)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="open exceptions, unresolved intents, open alerts (read-only)")
    sub.add_parser("history", help="every operator request and its result")
    sub.add_parser("apply", help="apply pending requests now (service stopped)")
    init = sub.add_parser("init", help="create the operator queue (once)")
    init.add_argument("--replace-lost", action="store_true",
                      help="start a new queue although the journal shows one was in use")

    def action(name, help_, *positional):
        p = sub.add_parser(name, help=help_)
        for pos in positional:
            p.add_argument(pos)
        p.add_argument("--note", required=True, help="what you checked at the broker")
        p.add_argument("--confirm", required=True, help="the exact confirmation words")
        return p

    s = action("settle", "settle an intent of unknown outcome", "order_ref", "outcome")
    s.add_argument("--quantity", type=int)
    s.add_argument("--price")
    action("clear", "clear a verified exception (LEDGER_REVERSAL)", "exception_id", "kind")
    action("ack", "acknowledge an informational exception", "exception_id", "kind")
    action("ack-signal", "acknowledge a held signal", "exception_id", "kind")
    action("clear-lockout", "clear a broker identity lockout", "account")
    action("release", "attest an exit absent at the broker for every client (default mode)",
           "order_ref")
    action("attribute", "attribute your own manual executions to one idea (default mode)",
           "idea_id", "executions")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"refusing: {exc}", file=sys.stderr)
        return 2
    problem = _paper_problem(config, args.cmd)
    if problem:
        print(f"refusing: {problem}", file=sys.stderr)
        return 2
    if args.cmd == "list":
        _print_list(config)
        return 0
    if args.cmd == "init":
        return _init(config, args.replace_lost)
    try:
        queue = Q.OperatorQueue(config.operator_db)
    except Q.OperatorQueueUnavailable as exc:
        print(f"operator queue unavailable ({exc}): operator actions are disabled; run "
              "`tb_operator.py init` (see docs/OPERATIONS.md)", file=sys.stderr)
        return 2
    if args.cmd == "history":
        print(json.dumps(queue.requests(), indent=2, default=str))
        return 0
    if args.cmd != "apply":
        spec = {
            "settle": (Q.SETTLE, lambda a: a.order_ref),
            "clear": (Q.CLEAR, lambda a: a.exception_id),
            "ack": (Q.ACKNOWLEDGE, lambda a: a.exception_id),
            "ack-signal": (Q.ACKNOWLEDGE_SIGNAL, lambda a: a.exception_id),
            "clear-lockout": (Q.CLEAR_IDENTITY_LOCKOUT, lambda a: a.account),
            "release": (Q.RELEASE, lambda a: a.order_ref),
            "attribute": (Q.ATTRIBUTE, lambda a: a.idea_id),
        }[args.cmd]
        outcome = getattr(args, "outcome", None)
        if args.cmd == "release":
            outcome = cat.RELEASE_OUTCOME
        elif args.cmd == "attribute":
            outcome = args.executions
        try:
            request_id = queue.enqueue(
                at=datetime.now(UTC), operator=args.operator or getpass.getuser(), origin="cli",
                action=spec[0], target=spec[1](args), kind=getattr(args, "kind", None),
                outcome=outcome, quantity=getattr(args, "quantity", None),
                avg_price=getattr(args, "price", None), note=args.note, confirmation=args.confirm,
            )
        except Q.OperatorInputError as exc:
            print(f"not queued: {exc}", file=sys.stderr)
            return 2
        print(f"queued as request {request_id}")
    if config.mode == "paper":  # paper-portfolio-1: only the paper service applies it, never here
        print("the paper service applies it on its next cycle (after the HALT is removed); see "
              "`history`")
        return 0
    try:
        results = _apply_now(config)
    except Q.OperatorQueueUnavailable as exc:
        print(f"operator queue unavailable ({exc})", file=sys.stderr)
        return 2
    except ConfigError as exc:
        print(f"refusing: {exc}", file=sys.stderr)
        return 2
    if results is None:
        print("the service holds the execution store: it applies pending requests on its next "
              "cycle (see `history`)")
        return 0
    print(json.dumps(results, indent=2))
    return 3 if any(r["status"] == "REFUSED" for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
