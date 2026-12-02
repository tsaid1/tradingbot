#!/usr/bin/env python3
"""THE ONE WRITER of an operator session's instructions (paper mode, ``[paper] instructions =
"operator"``; the owner's DECIDED 89 and 91; docs/RUNTIME.md, paper mode). Run by the owner, on
the session machine, while the service runs:

    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python scripts/paper_operator_line.py \
        --config <paper runtime config> 'Closing our $SPX long.'

It appends the instruction (one argument; quote it in SINGLE quotes, so the shell leaves a "$"
alone) as the next line of the session's replay file (the config's ``[source] file``), stamped
NOW from this machine's clock (UTC), chained to the line before it. It takes NO time argument:
the 90 seconds count from the moment the line is written. It prints what it wrote. For the whole
session nothing else may write that file: the service cannot tell who wrote a line, and anything
running as your user (agents and workers under your account included) could add one; keep the
machine awake and its clock unstepped (docs/RUNTIME.md, the operator session's preconditions).

    ... paper_operator_line.py --config <paper runtime config> --new-file

starts a new file: before the session, and after a chain break (the service refuses every line of
a broken file). The current file is kept as evidence, untouched, renamed
``<file>.<UTC time>.kept`` beside it; an empty private file (0600) takes its place.

It refuses (exit 2, nothing written) a config that is not a paper config with ``[paper]
instructions = "operator"``, a replay file that is not the user's own with mode 0600, a file whose
chain is broken or whose last line is incomplete, an empty instruction, and a machine clock that
reads earlier than the last line's stamp. Exit 0: written. Exit 1: an unexpected fault.
"""
from __future__ import annotations

import argparse
import json
import sys

# No bytecode: a cache file under src makes the session's checkout unclean for its build record.
sys.dont_write_bytecode = True

from tradingbot.runtime.config import ConfigError, load_config
from tradingbot.runtime.operator_lines import (
    WriteRefused,
    append_line,
    start_new_file,
    unread_lines,
)


def _operator_config(config_path: str):
    config = load_config(config_path)
    if config.mode != "paper" or config.paper is None or config.paper.instructions != "operator":
        raise ConfigError("this writer writes only for a paper session whose config says [paper] "
                          "instructions = \"operator\"; this config does not")
    return config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", required=True, help="the paper runtime config of the session")
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("text", nargs="?", help="the instruction, in single quotes")
    what.add_argument("--new-file", action="store_true",
                      help="keep the current file as evidence and start an empty one")
    parser.add_argument("--force", action="store_true",
                        help="with --new-file: even while the service has not read every line of "
                             "the current file (those lines will never be read)")
    args = parser.parse_args(argv)
    if args.force and not args.new_file:
        parser.error("--force goes with --new-file only")
    try:
        config = _operator_config(args.config)
        path = config.source.file
        if args.new_file:
            unread = unread_lines(path, config.runtime_db)
            if unread and not args.force:
                raise WriteRefused(f"{unread} line(s) of the current file are not yet read by the "
                                   "service: wait for its next cycle, then start the new file; "
                                   "--force starts it anyway (those lines will never be read)")
            kept = start_new_file(path)
            print(json.dumps({"new_file": str(path), "kept": str(kept) if kept else None}))
            return 0
        written = append_line(path, args.text)
    except (ConfigError, WriteRefused) as exc:
        print(f"nothing written: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - reported, never a traceback with the file's path
        print(f"nothing known to be written: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({**written, "text": args.text}))
    print(f"line {written['seq']} written at {written['published_at']}: the service must read it "
          "within 90 seconds of that moment, or it is not acted on")
    return 0


if __name__ == "__main__":
    sys.exit(main())
