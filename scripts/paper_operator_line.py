#!/usr/bin/env python3
"""THE ONE WRITER of an operator session's instructions (paper mode, ``[paper] instructions =
"operator"``; the owner's DECIDED 89 and 91; docs/RUNTIME.md, paper mode). Run by the owner, on
the session machine, while the service runs:

    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python scripts/paper_operator_line.py \
        --config <paper runtime config>

then type the instruction at its prompt and press Enter (or pipe it in). Typed there, the text
never enters the shell's history, needs no quoting, and cannot be re-run by recalling an earlier
command. One instruction per write, on one line: a text holding a line end is refused (two lines
piped in at once are two instructions; write each by itself). The text may also be given as one
argument, in SINGLE quotes (so the shell leaves a "$" alone):
... --config <paper runtime config> 'Closing our $SPX long.'

It appends the instruction as the next line of the session's replay file (the config's
``[source] file``), stamped NOW from this machine's clock (UTC), chained to the line before it. It
takes NO time argument: the 90 seconds count from the moment the line is written. It prints what
it wrote. For the whole session nothing else may write that file: the service cannot tell who
wrote a line, and anything running as your user (agents and workers under your account included)
could add one; keep the machine awake and its clock unstepped (docs/RUNTIME.md, the operator
session's preconditions).

A REPEATED INSTRUCTION is refused: a text identical to an earlier instruction of the same file
(the instruction written twice is acted on twice: a reduction reduces again, an opening written
again after its idea closed opens a new idea). The refusal names the earlier line's number and
time and writes nothing. If you mean it again, add --again.

    ... paper_operator_line.py --config <paper runtime config> --new-file

starts a new file: before the session, and after a chain break (the service refuses every line of
a broken file). The current file is kept as evidence, untouched, renamed
``<file>.<UTC time>.kept`` beside it; a new private file (0600) takes its place, holding one
first record (not an instruction): what the writer knew of the old file. While the service's
store shows lines of the current file not yet read, --new-file refuses (wait one cycle); with
--force it starts the new file anyway, and those lines are NEVER read: the writer prints their
numbers, the first record keeps them, and the service alerts them (at once, and again on the
session's schedule) until you acknowledge them:

    ... paper_operator_line.py --config <paper runtime config> --acknowledge-unread

With no runtime store to say what was read (before the session), the writer says so and the
first record keeps "unread: unknown" (alerted the same way).

A SECOND NEW FILE over lines never read that you have not acknowledged is refused: a new file
would end their alert without an acknowledgment. Acknowledge first (--acknowledge-unread), then
start the new file. Over a broken file an acknowledgment after the break does not count: only
--new-file --force starts the new file, and that alert then ends WITHOUT an acknowledgment (the
journal keeps its rows and shows none).

NOT ITS OWN FILE: the writer writes only into its own chain. A file at the config's path that it
did not start (an empty file: every file it starts holds its first record; or a first line that is
not the writer's, such as the S&P 500 collector's delivery file) is refused, for an instruction
and for --new-file alike; only --new-file --force moves such a file aside (untouched) and starts
the writer's own. Keep the operator's file in a folder of its own, never the collector's, and
never point an operator config at the collector's file.

It refuses (exit 2, nothing written) a config that is not a paper config with ``[paper]
instructions = "operator"``, a replay file that is not the user's own with mode 0600, a file that
is not its own chain, a file whose chain is broken or whose last line is incomplete, an empty
instruction, a repeated instruction without --again, and a machine clock that reads earlier than
the last line's stamp. Exit 0: written. Exit 1: an unexpected fault.
"""
from __future__ import annotations

import argparse
import json
import sys

# No bytecode: a cache file under src makes the session's checkout unclean for its build record.
sys.dont_write_bytecode = True

from tradingbot.runtime.config import ConfigError, load_config
from tradingbot.runtime.operator_lines import (
    UNKNOWN,
    WriteRefused,
    acknowledge_unread,
    start_operator_file,
    write_instruction,
)


def _operator_config(config_path: str):
    config = load_config(config_path)
    if config.mode != "paper" or config.paper is None or config.paper.instructions != "operator":
        raise ConfigError("this writer writes only for a paper session whose config says [paper] "
                          "instructions = \"operator\"; this config does not")
    return config


def _text_from_stdin() -> str:
    """The instruction from standard input: one line typed at the prompt (a terminal), or what
    was piped in, without its final line end. Never from the shell's command line."""
    if sys.stdin is None:
        return ""
    if sys.stdin.isatty():
        print("instruction (one line; Enter writes it, Ctrl-C writes nothing): ", end="",
              file=sys.stderr, flush=True)
        try:
            return input()
        except EOFError:
            return ""
    return sys.stdin.read().removesuffix("\n").removesuffix("\r")


def _new_file_words(started: dict, runtime_db) -> str:
    """What the owner reads after --new-file: plainly, whether a line of the old file is lost."""
    unread, last = started["unread"], started["old_last_line"]
    if unread == UNKNOWN:
        return (f"new file started. No runtime store at {runtime_db}: nothing can say whether the "
                f"old file's {last} line(s) were read; the new file records \"unread: unknown\". "
                "If an instruction there still stands, write it again. The service alerts this "
                "and repeats it on the session's schedule until you run --acknowledge-unread"
                + _ended_words(started))
    if unread:
        return (f"new file started with --force: {len(unread)} line(s) of the old file were "
                f"never read by the service and never will be: line(s) "
                f"{', '.join(map(str, unread))} of its {last}. If an instruction among them "
                "still stands, write it again. The service alerts this and repeats it on the "
                "session's schedule until you run --acknowledge-unread"
                + _ended_words(started))
    words = (f"new file started; no instruction of the old file is left unread ({last} "
             "line(s))" if last else "new file started")
    return words + _ended_words(started)


def _ended_words(started: dict) -> str:
    """The forced case over a first record whose lines never read were not acknowledged."""
    ended = started.get("ended_unacknowledged")
    if ended is None:
        return ""
    what = ("whose reading was unknown" if ended == UNKNOWN
            else f"line(s) {', '.join(map(str, ended))}")
    return (f". With --force, the alert of the lines never read that the old file's first record "
            f"named ({what}) ends now WITHOUT an acknowledgment: the journal keeps its rows and "
            "shows no acknowledgment")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", required=True, help="the paper runtime config of the session")
    what = parser.add_mutually_exclusive_group()
    what.add_argument("text", nargs="?",
                      help="the instruction, in single quotes (none: it is read from standard "
                           "input, at a prompt, so that it never enters the shell's history)")
    what.add_argument("--new-file", action="store_true",
                      help="keep the current file as evidence and start a new one")
    what.add_argument("--acknowledge-unread", action="store_true",
                      help="acknowledge the old file's lines that the new file's first record "
                           "names as never read (the service then stops alerting them)")
    parser.add_argument("--again", action="store_true",
                        help="with an instruction: write it even though an earlier line of the "
                             "file has exactly the same text (it is acted on again)")
    parser.add_argument("--force", action="store_true",
                        help="with --new-file: even while the service has not read every line of "
                             "the current file (those lines will never be read)")
    args = parser.parse_args(argv)
    if args.force and not args.new_file:
        parser.error("--force goes with --new-file only")
    if args.again and (args.new_file or args.acknowledge_unread):
        parser.error("--again goes with an instruction only")
    try:
        config = _operator_config(args.config)
        path = config.source.file
        if args.new_file:
            started = start_operator_file(path, config.runtime_db, force=args.force)
            print(json.dumps(started))  # what was done, as data; the plain words beside it
            print(_new_file_words(started, config.runtime_db), file=sys.stderr)
            return 0
        if args.acknowledge_unread:
            done = acknowledge_unread(path)
            print(json.dumps(done))
            print(f"acknowledged at {done['at']} (line {done['seq']}): the service no longer "
                  "alerts the old file's unread lines", file=sys.stderr)
            return 0
        text = args.text if args.text is not None else _text_from_stdin()
        written = write_instruction(path, text, again=args.again)
    except (ConfigError, WriteRefused) as exc:
        print(f"nothing written: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - reported, never a traceback with the file's path
        print(f"nothing known to be written: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({**written, "text": text}))
    print(f"line {written['seq']} written at {written['published_at']}: the service must read it "
          "within 90 seconds of that moment, or it is not acted on")
    return 0


if __name__ == "__main__":
    sys.exit(main())
