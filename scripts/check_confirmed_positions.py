"""READ-ONLY check to run BEFORE turning on [interpreter] follow_confirmed_positions.

    python scripts/check_confirmed_positions.py STATE_DIR

Reads the stored interpreter context (STATE_DIR/runtime.sqlite3) and the execution ledger
(STATE_DIR/execution.sqlite3), both opened read-only (SQLite URI mode=ro; nothing is written, created or
migrated), and prints, per asset and side, the lots the bot still holds (ledger quantity > 0, same side)
of ideas whose close the publisher stated: idea ids and counts only, never post text.

Exit code 0: no asset and side has two or more such lots. Exit code 1: at least one has (with the switch
on, every exit or stop change there is held with MULTIPLE_CONFIRMED_POSITIONS_OF_STATED_CLOSED_IDEAS, and
for a stock or ETF every later opening too, until a person resolves the lots: docs/RUNTIME.md,
"Confirmed positions"). Exit code 2: a database is missing or unreadable.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from collections import defaultdict
from contextlib import closing
from pathlib import Path

from tradingbot.runtime.store import context_from_json


def _read_only(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise FileNotFoundError(path.name)
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.execute("PRAGMA query_only = ON")
    return conn


def stated_closed_lots(state_dir: Path) -> dict[tuple[str, str], list[tuple[str, int]]]:
    """{(asset, side): [(idea_id, ledger quantity), ...]} for every stated-closed idea the bot holds."""
    with closing(_read_only(state_dir / "runtime.sqlite3")) as rt:
        row = rt.execute("SELECT value FROM kv WHERE key='interpreter_context'").fetchone()
    ideas = context_from_json(json.loads(row[0])).ideas if row else {}
    with closing(_read_only(state_dir / "execution.sqlite3")) as ex:
        ledger = {r[0]: (r[1], int(r[2])) for r in
                  ex.execute("SELECT idea_id, position_side, quantity FROM exec_positions")}
    out: dict[tuple[str, str], list[tuple[str, int]]] = defaultdict(list)
    for idea_id, idea in sorted(ideas.items()):
        side = getattr(idea.side, "value", idea.side)
        held = ledger.get(idea_id)
        if idea.closed_at is not None and held is not None and held[1] > 0 and held[0] == side:
            out[(idea.asset, side)].append((idea_id, held[1]))
    return dict(out)


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: python scripts/check_confirmed_positions.py STATE_DIR", file=sys.stderr)
        return 2
    try:
        lots = stated_closed_lots(Path(argv[1]).expanduser())
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        print(f"UNREADABLE {type(exc).__name__}", file=sys.stderr)
        return 2
    blocked = 0
    for (asset, side), items in sorted(lots.items()):
        flag = "BLOCKED" if len(items) > 1 else "ok"
        blocked += len(items) > 1
        print(f"{asset} {side} lots={len(items)} {flag} " + " ".join(f"{i}:q{q}" for i, q in items))
    print(f"assets_and_sides_with_lots={len(lots)} blocked={blocked}")
    return 1 if blocked else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
