"""Count the paper portfolio campaign's completed round trips (paper-portfolio-1, DECIDED 80). READS ONLY.

    PYTHONPATH=src python scripts/paper_portfolio_count.py --state-dir <the runtime's state directory> [--json]
    PYTHONPATH=src python scripts/paper_portfolio_count.py --state-dir <the runtime's state directory> --held

Reads the campaign's runtime state directory (its execution journal and its service events, opened
read-only; nothing is written, no broker is touched) and prints the completed round trips per family
against the owner's target of 36, and which of his four kinds each included: an overlapping idea, a
reduction, an amendment, a reconnect (``tradingbot.runtime.portfolio.count_round_trips`` says what
each means). Counts only: no level, no account, no post. With ``--held``: each idea the ledger holds,
what it holds and the references of its stop and target (for the attribution of a sale by hand,
docs/RUNTIME.md, paper portfolio mode).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from tradingbot.runtime.portfolio import count_round_trips, held_ideas, render_count, render_held


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--state-dir", required=True, help="the paper session's runtime state dir")
    parser.add_argument("--json", action="store_true", help="the counts as JSON")
    parser.add_argument("--held", action="store_true",
                        help="each idea held and its orders' references (a sale by hand)")
    args = parser.parse_args(argv)
    state = Path(args.state_dir).expanduser()
    if not (state / "execution.sqlite3").is_file() or not (state / "runtime.sqlite3").is_file():
        print(f"refused: {state} holds no runtime state of a paper session", file=sys.stderr)
        return 2
    if args.held:
        held = held_ideas(state)
        print(json.dumps(held, indent=1) if args.json else render_held(held))
        return 0
    report = count_round_trips(state)
    print(json.dumps(report, indent=1) if args.json else render_count(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
