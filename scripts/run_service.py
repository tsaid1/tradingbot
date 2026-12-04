#!/usr/bin/env python3
"""Run the TradingBot runtime service. Every order, fill and position is simulated in two modes:
``mode = "mock"`` (an invented market) or ``mode = "shadow"`` (real read-only IBKR paper quotes;
nothing is ever sent to a broker but the read-only adapter's market-data and read requests).
``mode = "paper"`` (NOT authorized to run; the owner approves each session) places the orders of
ONE named paper experiment on the paper account, paper-runtime-1 or paper-portfolio-1, as the
private order config names it (docs/RUNTIME.md).

    PYTHONPATH=src python scripts/run_service.py --config path/to/runtime.toml
    PYTHONPATH=src python scripts/run_service.py --config runtime.toml --once  # not paper
    PYTHONPATH=src python scripts/run_service.py --config runtime.toml --source replay:posts.jsonl
    PYTHONPATH=src python scripts/run_service.py --config replay.toml --source replay:posts.jsonl \
        --allow-candidate-lexicon      # an offline replay with a CANDIDATE lexicon (docs/RUNTIME.md)

Exit codes: 0 after a clean stop (or one cycle with --once), 2 when the config is refused,
1 on an unhandled fault. See docs/RUNTIME.md.
"""

from __future__ import annotations

import argparse
import json
import signal
import sys

# No bytecode is written by the service (every mode): a cache file under src would make a paper
# session's checkout unclean for its build record (docs/RUNTIME.md, paper mode).
sys.dont_write_bytecode = True

from tradingbot.execution.coordinator import ExecutionStoreLocked
from tradingbot.ibkr.errors import ConfigError as OrderConfigError
from tradingbot.runtime.app import build_service, with_replay_source
from tradingbot.runtime.config import DEFAULT_CONFIG_PATH, ConfigError, load_config

# The collector's delivery file as the source with the session marked a rehearsal (N3).
REHEARSAL_BANNER = ("REHEARSAL: this session acts on the posts of an S&P 500 collector in TEST "
                    "MODE (invented posts); it is never a session on the publisher's own posts")


def paper_banner(inputs: dict) -> list[str]:
    """The start message of a paper session, for its approval to name (docs/RUNTIME.md): the
    session inputs, a line of its own when the session is marked a rehearsal, and, with the
    collector's delivery file as the source, the notification channels (F3)."""
    lines = ["paper session inputs (SHA-256): " + json.dumps(inputs, sort_keys=True)]
    if inputs.get("delivery_rehearsal") is True:
        lines.append(REHEARSAL_BANNER)
    channels = inputs.get("delivery_notify_channels")
    if channels is not None:
        lines.append("NOTIFICATION CHANNELS: " + (", ".join(channels) or "none") + (
            "" if "macos" in channels else
            " (none of them shows on the screen: [notify] macos = true adds the macOS banner)"))
    return lines


def running_banner(config, service) -> str:
    """The line printed when the service starts its cycles. In paper mode it names the experiment
    the binding serves (``service.broker.experiment``, the caps of the session already built), so
    a paper-portfolio-1 session never announces paper-runtime-1."""
    if config.mode == "paper":
        what = f"ORDERS on the paper account of experiment {service.broker.experiment.name}"
    else:
        what = {"shadow": "simulated fills at read-only real quotes"}.get(config.mode,
                                                                          "simulated broker")
    return f"service running ({config.mode} mode: {what}); heartbeat at {config.heartbeat_file}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--config",
        default=str(DEFAULT_CONFIG_PATH),
        help=f"runtime TOML (default {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument("--once", action="store_true", help="run one cycle and exit")
    parser.add_argument("--source", help="override the source: replay:<file.jsonl>")
    parser.add_argument("--allow-candidate-lexicon", action="store_true",
                        help="offline replay only: accept a CANDIDATE lexicon (unapproved "
                             "vocabulary proposals) as [interpreter] lexicon_path")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        if args.once and config.mode == "paper":  # liveness: nothing watches the exits after it
            raise ConfigError("--once never runs in paper mode: the exits are watched only while "
                              "the service runs (docs/RUNTIME.md, paper mode, liveness)")
        if args.source:
            kind, _, value = args.source.partition(":")
            if kind != "replay" or not value:
                raise ConfigError("--source must be replay:<file>")
            config = with_replay_source(config, value)
        service = build_service(config, allow_candidate_lexicon=args.allow_candidate_lexicon)
    # the order config's loader raises the read-only adapter's own ConfigError (SDK-free), not
    # the runtime's: an unreadable or invalid order config is refused as any config error is
    except (ConfigError, OrderConfigError, ExecutionStoreLocked) as exc:
        print(f"refusing to start: {exc}", file=sys.stderr)
        return 2

    if config.mode == "paper":  # for the session's approval to name (docs/RUNTIME.md)
        for line in paper_banner(service.paper_inputs):
            print(line, flush=True)
    stopping = {"flag": False}

    def stop(signum, _frame):
        stopping["flag"] = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        if args.once:
            report = service.run_once()
            print(
                json.dumps(
                    {
                        "posts_processed": report.posts_processed,
                        "held_actions": report.held_actions,
                        "duplicates": report.duplicates,
                        "skipped": report.skipped,
                        "faults": report.faults,
                        "reconciliation_clean": report.reconciliation_clean,
                        "unexplained": report.unexplained,
                        "halted": report.halted,
                    },
                    indent=2,
                )
            )
        else:
            print(running_banner(config, service), flush=True)
            service.run_forever(stop=lambda: stopping["flag"])
    except Exception as exc:  # noqa: BLE001 - an unhandled fault exits non-zero
        print(f"unhandled fault: {type(exc).__name__}", file=sys.stderr)
        return 1
    finally:
        if config.mode in ("shadow", "paper"):  # streams closed, the session disconnected
            service.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
