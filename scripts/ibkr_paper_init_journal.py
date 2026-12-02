"""Create the submission journal for the paper order experiment ONCE (offline: opens no socket).

    python scripts/ibkr_paper_init_journal.py [--config PATH]

Reads the private order config (same file-safety rules as every other read), then creates
``<state_dir>/ibkr_paper_orders/<experiment>.submissions`` with its header (experiment name,
masked account, creation time, digest of the code-defined caps) and its head anchor. Refuses if a
journal already exists. The order session never creates the journal; without it nothing can be
placed (SUBMISSION_COUNT_UNKNOWN). See docs/IBKR_PAPER_ORDERS.md.

The repeatable TLT session type (``orders = "paper-tlt-session"``): one journal PER SESSION, named
by its New York date, created once with the session's plan sealed into its header:

    python scripts/ibkr_paper_init_journal.py --session-date 2026-12-08 --probes P1,P3,P5,P4

The date is today's or a later one (never a past one); the probes come from the fixed menu, in
order, each at most once, within the session's 12 submissions (``tlt_plan.validate_plan``). A
second journal for the same date is refused: one session per trading day.
"""
from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime

from tradingbot.ibkr_orders import tlt_plan as TP
from tradingbot.ibkr_orders.caps import daily_caps
from tradingbot.ibkr_orders.config import DEFAULT_ORDER_CONFIG_PATH, load_order_config
from tradingbot.ibkr_orders.counter import JournalExists, init_journal


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", default=str(DEFAULT_ORDER_CONFIG_PATH),
                        help=f"private order config (default {DEFAULT_ORDER_CONFIG_PATH})")
    parser.add_argument("--session-date", default=None,
                        help="the repeatable TLT session only: its New York date, YYYY-MM-DD")
    parser.add_argument("--probes", default=None,
                        help="the repeatable TLT session only: its probes in order, e.g. "
                             "P1,P3,P5,P4")
    args = parser.parse_args(argv)
    cfg = load_order_config(args.config)
    if not cfg.experiment.daily:
        if args.session_date is not None or args.probes is not None:
            print(f"refused: --session-date and --probes belong to the repeatable session type; "
                  f"{cfg.experiment.name} is an experiment with one journal", file=sys.stderr)
            return 2
        try:
            path = init_journal(cfg.state_dir, cfg.experiment, cfg.connection.masked_account())
        except JournalExists as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 1
        print(f"journal created for {cfg.experiment.name} "
              f"({cfg.connection.masked_account()}): {path}")
        return 0
    if args.session_date is None or args.probes is None:
        print(f"refused: {cfg.experiment.name} needs --session-date YYYY-MM-DD and --probes "
              "P1,P3,... (the session's plan, sealed into its journal)", file=sys.stderr)
        return 2
    try:
        day = TP.parse_session_date(args.session_date)
        plan = TP.parse_probes(args.probes)
    except TP.PlanRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    today = TP.new_york_date(datetime.now(UTC))
    if day < today:
        print(f"refused: {day} is before today's New York date {today}", file=sys.stderr)
        return 2
    caps = daily_caps(cfg.experiment, day)
    header = TP.plan_header(day, plan)
    try:
        path = init_journal(cfg.state_dir, caps, cfg.connection.masked_account(), plan=header)
    except JournalExists as exc:
        print(f"refused: {exc} (one session per trading day)", file=sys.stderr)
        return 1
    print(f"journal created for {caps.name} ({cfg.connection.masked_account()}), plan "
          f"{','.join(plan)} (worst case {header['worst_case_submissions']} of "
          f"{header['max_submissions']} submissions): {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
