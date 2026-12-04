"""Read-only IBKR executions reader (CONNECTS to TWS; run only by the owner, on a day with no
campaign session, with the service stopped).

    python scripts/ibkr_paper_executions.py --order-config PATH [--timeout SECONDS]

WHAT IT IS FOR (the first-session package, Part B1): to show that TWS reports YOUR MANUAL
executions to the bot's order client. On a day before the campaign, with the service stopped, make
one tiny manual trade in TWS in a contract the campaign does not trade (buy one share, then sell
it), then run this tool. It reads the day's executions as the order session's client id sees them:
it connects with the client id of the order session's private config (--order-config: the file
the service's paper mode names, e.g. ~/.config/tradingbot/ibkr/paper_orders.toml) and sends the
order session's executions request (the account code, nothing else).

READING THE OUTPUT. Each execution shows its own client_id and order_id. For an order you placed by
hand in TWS, client_id=0 and order_id=0 is what is EXPECTED (such an order belongs to no API
client), not what is known: record whatever TWS shows. An execution the bot placed shows the order
config's client id and its order id. THE PROOF'S CRITERION: both of your manual execution ids
appear.

CHECK THE CLIENT ID. The first line prints the client id the tool connected with. Compare it with
the client id the service's paper mode uses: an older order config (an earlier experiment's) reads
correctly but proves the wrong thing.

IF YOUR MANUAL EXECUTIONS DO NOT APPEAR: stop. Do not change TWS's "Master API client ID" to make
them appear: making the order client the master changes what the order session receives in
production, and that is the first-session package's decision, taken before the proof.

THE PROOF COUNTS ONLY UNDER THE CAMPAIGN'S OWN TWS SETTINGS: the Master API client ID above all,
set as the campaign will run and not changed for the read alone. The one exception is Read-Only
API, which is ON for the read (see THE CONFIG). Record the settings at the read: Read-Only API, the
Master API client ID, and the TWS version.

WHAT IT SHOWS: the request path, the day's executions as TWS answers an executions request under
that client id. It does not show live pushes (executions TWS sends to a connected client). The
request path is what the proof needs: the settlement of a sale by hand relies on a restart of the
service in the same session, which asks for the day's executions again (TWS reports the current
day's executions only).

ROWS IT DID NOT ASK FOR. A master client receives every client's order and execution traffic live.
The tool ignores all of it, an execution naming another account included (the order session, by
contrast, poisons itself on such a row). That is right for this tool: it reports only the rows of
its own request, each checked against the account (a foreign row there fails the read), and the
identity gate (exactly one managed account, the configured one) makes a foreign row impossible on a
single-account login.

USAGE RULE: only on a day with no campaign session. Stop the service first: two clients cannot hold
one client id. Never start the service while this tool is connected: a connected tool makes the
service's start, or its reconnect, fail on the duplicate client id. If TWS answers that the client
id is already in use (error 326), the tool exits 1 with "the service is running: stop it". It never
retries with another id: another id shows another client's view.

THE CONFIG. One private file, the order session's config. It is read with the read-only adapter's
file-safety checks (owner-only, mode 0600, regular file, no symlink) and its connection validation
(mode "paper", a loopback host, a paper port, client id 1 to 2,147,483,646, that is 1..2^31-2,
a paper-style account), and it is refused if it has no `orders` entry. Only its connection keys
are used. Every gate of the read-only adapter applies: the local preflight (paper profile and
listener owner), the identity gate (every managed account must be exactly that account) and the
read-only verification: TWS's "Read-Only API" setting must be ON while this tool runs.

WHAT IT CAN SEND: the connect path's START_API and config read, and one executions request.
Nothing else: it cannot place, cancel or modify an order. It writes NOTHING (no journal, state,
report or counter) and takes no output path.

OUTPUT: one line per execution of the current day that TWS returns (execution id, time, contract
id, side as TWS reports it: BOT bought, SLD sold; quantity; the execution's own client id and order
id). Never a price, an order reference or a symbol; the account is masked. Then a count line naming
the client id it connected with.

Exit 0: the read completed (also with zero executions). 1: the connection, the identity gate, the
read-only check, the request or the cleanup failed (error 326 included). 2: bad arguments or a
refused config (nothing is connected). See docs/IBKR_ADAPTER.md, section 10.
"""
from __future__ import annotations

import argparse
import os
import sys
from decimal import Decimal

from tradingbot.ibkr.config import (
    _KEYS,
    PaperConnectionConfig,
    read_private_toml,
    validate_config,
)
from tradingbot.ibkr.errors import (
    CleanupError,
    ConfigError,
    ConfigInvalid,
    IbkrConnectionError,
    IbkrError,
    IbkrRequestError,
)

CLIENT_ID_IN_USE = 326  # TWS: "client id is already in use"
IN_USE_WORDS = "the service is running: stop it"
DEFAULT_TIMEOUT = 10.0  # seconds for the executions request (execDetailsEnd)
MAX_TIMEOUT = 120.0


def order_connection(path: str | os.PathLike) -> PaperConnectionConfig:
    """The order session's connection, from its private config: the same file-safety read and the
    same connection validation the order loader itself applies. A file without an ``orders``
    entry (the read-only paper.toml, say) is refused. Only connection keys are read from it."""
    data = read_private_toml(path)
    if "orders" not in data:
        raise ConfigInvalid("not the order session's config: it has no 'orders' entry")
    return validate_config({k: data[k] for k in _KEYS if k in data})


def _quantity(value: Decimal | None) -> str:
    return "absent" if value is None else format(value.normalize(), "f")


def format_row(n: int, row) -> str:
    """One execution: no price, order reference, symbol or account (the row carries none)."""
    return (f"execution {n}: exec_id={row.exec_id or '(none)'} time=\"{row.time}\" "
            f"con_id={row.con_id} side={row.side or '(none)'} quantity={_quantity(row.quantity)} "
            f"client_id={row.client_id} order_id={row.order_id}")


def read_executions(cfg: PaperConnectionConfig, timeout: float) -> int:
    """Connect (every gate of the read-only adapter), read once, disconnect on every path."""
    from tradingbot.ibkr.executions_read import ExecutionsReadSession  # needs the SDK

    print(f"executions reader: account {cfg.masked_account()}, client id {cfg.client_id} "
          "(the order config's: the order session's client id)")
    session = ExecutionsReadSession(cfg, request_timeout=timeout)
    rows = None
    code = 0
    try:
        session.connect()
        rows = session.executions()
    except IbkrRequestError as exc:
        code = 1
        if exc.code == CLIENT_ID_IN_USE:
            print(f"client id {cfg.client_id} is already in use (TWS error {CLIENT_ID_IN_USE}): "
                  f"{IN_USE_WORDS}", file=sys.stderr)
        else:
            print(f"read failed: {type(exc).__name__}: {exc}", file=sys.stderr)
    except IbkrConnectionError as exc:
        code = 1
        print(f"read failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        print("(a client id already in use can also end the connection this way: make sure the "
              "service is stopped)", file=sys.stderr)
    except IbkrError as exc:
        code = 1
        print(f"read failed: {type(exc).__name__}: {exc}", file=sys.stderr)
    finally:
        try:
            session.disconnect()
        except CleanupError as exc:
            code = 1
            print(f"cleanup failed: {exc}", file=sys.stderr)
    if rows is not None:
        for n, row in enumerate(rows, 1):
            print(format_row(n, row))
        print(f"executions: {len(rows)} today, as TWS reports them to client id {cfg.client_id} "
              f"(repeated execution ids ignored: {session.duplicate_reports})")
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--order-config", required=True,
                        help="the order session's private TOML config (the file the service's "
                             "paper mode names); only its connection keys are used")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT,
                        help=f"seconds to wait for the executions (default {DEFAULT_TIMEOUT:g}, "
                             f"maximum {MAX_TIMEOUT:g})")
    args = parser.parse_args(argv)
    if not 0 < args.timeout <= MAX_TIMEOUT:
        print(f"arguments refused: --timeout must be in (0, {MAX_TIMEOUT:g}]", file=sys.stderr)
        return 2
    try:
        cfg = order_connection(args.order_config)
    except ConfigError as exc:
        print(f"order config refused: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    return read_executions(cfg, args.timeout)


if __name__ == "__main__":
    sys.exit(main())
