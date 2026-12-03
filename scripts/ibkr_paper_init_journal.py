"""Create the submission journal for the paper order experiment ONCE (offline: opens no socket).

    python scripts/ibkr_paper_init_journal.py [--config PATH] [--campaign-balance USD]

Reads the private order config (same file-safety rules as every other read), then creates
``<state_dir>/ibkr_paper_orders/<experiment>.submissions`` with its header (experiment name,
masked account, creation time, digest of the code-defined caps) and its head anchor. Refuses if a
journal already exists. The order session never creates the journal; without it nothing can be
placed (SUBMISSION_COUNT_UNKNOWN). See docs/IBKR_PAPER_ORDERS.md.

``paper-portfolio-1`` (DECIDED 80) only: ``--campaign-balance`` is REQUIRED, the campaign's balance
the owner approved (the paper account's net liquidation in USD, e.g. 1000000), recorded once in the
campaign journal's header; every opening is refused when the broker's balance read differs from it
by more than the experiment's tolerance. Refused for every other experiment.
"""
from __future__ import annotations

import argparse
import sys

from tradingbot.ibkr_orders.config import DEFAULT_ORDER_CONFIG_PATH, load_order_config
from tradingbot.ibkr_orders.counter import CounterError, JournalExists, init_journal
from tradingbot.ibkr_orders.portfolio import init_portfolio_journal


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", default=str(DEFAULT_ORDER_CONFIG_PATH),
                        help=f"private order config (default {DEFAULT_ORDER_CONFIG_PATH})")
    parser.add_argument("--campaign-balance", default=None,
                        help="paper-portfolio-1 only (required there): the campaign's balance in "
                             "USD as the owner approved it")
    args = parser.parse_args(argv)
    cfg = load_order_config(args.config)
    portfolio = cfg.experiment.portfolio is not None
    if portfolio != (args.campaign_balance is not None):
        print(f"refused: --campaign-balance is {'required' if portfolio else 'refused'} for "
              f"{cfg.experiment.name}", file=sys.stderr)
        return 1
    try:
        if portfolio:
            path = init_portfolio_journal(cfg.state_dir, cfg.experiment,
                                          cfg.connection.masked_account(), args.campaign_balance)
        else:
            path = init_journal(cfg.state_dir, cfg.experiment, cfg.connection.masked_account())
    except (JournalExists, CounterError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    print(f"journal created for {cfg.experiment.name} "
          f"({cfg.connection.masked_account()}): {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
