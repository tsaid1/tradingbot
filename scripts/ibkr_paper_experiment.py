"""The staged paper order experiments. CONNECTS to the paper TWS and PLACES PAPER ORDERS. The
private order config names the experiment (``orders = ...``); its stages are fixed in code. Run
only with the owner's explicit authorization of that experiment, one stage at a time, following
docs/IBKR_PAPER_ORDERS.md ("Staged runbook"; paper-test-2: its own section).

paper-test-1 (over; it can never place again):

    python scripts/ibkr_paper_experiment.py stage0-refusal            # Read-Only ON; 0 orders
    python scripts/ibkr_paper_experiment.py stage1-lookups            # Read-Only OFF; 0 orders
    python scripts/ibkr_paper_experiment.py stage2-unfillable-bracket # 2 submissions
    python scripts/ibkr_paper_experiment.py stage3-lifecycle          # 4 or 6 on a pass, at most 7
                                                                      # (9 total)
    python scripts/ibkr_paper_experiment.py abort                     # cancels this client's
                                                                      # working orders by id

Each stage refuses unless the previous stage passed, never repeats a passed stage, writes one
JSON evidence file (masked account only) beside the journal and stops.

paper-test-2 (10 submissions at most; NOT authorized):

    python scripts/ibkr_paper_experiment.py stage0-refusal             # Read-Only ON; 0 orders
    python scripts/ibkr_paper_experiment.py stage1-lookups             # Read-Only OFF; 0 orders
    python scripts/ibkr_paper_experiment.py stage2-single-unfillable   # 1 submission
    python scripts/ibkr_paper_experiment.py stage3-unfillable-bracket  # 2 submissions
    python scripts/ibkr_paper_experiment.py stage4-lifecycle           # at most 7
    python scripts/ibkr_paper_experiment.py abort

paper-test-3 (one SPY share, index-fired protection; 13 submissions at most; NOT authorized):

    python scripts/ibkr_paper_experiment.py stage0-refusal               # Read-Only ON; 0 orders
    python scripts/ibkr_paper_experiment.py stage1-lookups               # reads, LIVE SPY and SPX
    python scripts/ibkr_paper_experiment.py stage2-conditional-single    # 1 submission
    python scripts/ibkr_paper_experiment.py stage3-conditional-bracket   # 3 submissions
    python scripts/ibkr_paper_experiment.py stage4-index-lifecycle       # 5 on a pass, at most 9
    python scripts/ibkr_paper_experiment.py abort

paper-test-3: one recorded full suite per unchanged build, completed before the market opens
(scripts/ibkr_paper_build_record.py record; the runbook). Its stages 2, 3 and 4 are REFUSED here,
before connecting, unless the build this script runs from passes the check against the record
<state_dir>/ibkr_paper_orders/paper-test-3.evidence/build-<commit>.json (the commit of this
checkout). Before stages 0 and 1: python scripts/ibkr_paper_build_record.py check --record RECORD.
This script never writes Python bytecode (a cache file under src would make the build unclean).

A stage name that is not a stage of the configured experiment is refused before connecting. There is no flag to skip
or repeat a stage. Exit 0 only when the stage passed.

The repeatable TLT session type (``orders = "paper-tlt-session"``; NOT authorized): one session per
New York trading day, its plan sealed into its journal by scripts/ibkr_paper_init_journal.py;
every command names the same plan and runs ONE step:

    python scripts/ibkr_paper_experiment.py session-refusal --session-date D --probes P1,P3,P5,P4
    python scripts/ibkr_paper_experiment.py session-lookups --session-date D --probes ...
    python scripts/ibkr_paper_experiment.py P1 --session-date D --probes ...   # the next probe
    python scripts/ibkr_paper_experiment.py abort                              # today's session

Every probe (P1 to P9, and P4's second read) is REFUSED here, before connecting, unless the build
this script runs from passes the check against the record
<state_dir>/ibkr_paper_orders/paper-tlt-session-<YYYYMMDD>.evidence/build-<commit>.json.
"""
from __future__ import annotations

import argparse
import importlib.util
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.dont_write_bytecode = True  # the checkout stays clean for the build check (no cache files)

from tradingbot.ibkr_orders import tlt_plan as TP
from tradingbot.ibkr_orders import tlt_session as TS
from tradingbot.ibkr_orders.config import (
    DEFAULT_ORDER_CONFIG_PATH,
    load_order_config,
)
from tradingbot.ibkr_orders.experiment import (
    ABORT,
    INDEX_BRACKET,
    INDEX_LIFECYCLE,
    INDEX_SINGLE,
    PAPER_TEST_3_PLAN,
    PLANS,
    StageRefused,
    evidence_dir,
    run_stage,
)

ALL_STAGES = tuple(dict.fromkeys(x for p in PLANS.values() for x in p.stages))
# paper-test-3's order-capable stages: refused without a passing check of the build (B3)
P3_ORDER_STAGES = frozenset(PAPER_TEST_3_PLAN.stage(k)
                            for k in (INDEX_SINGLE, INDEX_BRACKET, INDEX_LIFECYCLE))


def _build_module():
    spec = importlib.util.spec_from_file_location(
        "ibkr_paper_build_record", Path(__file__).resolve().with_name("ibkr_paper_build_record.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


BUILD = _build_module()


def build_check(config_path) -> tuple[str | None, str]:
    """paper-test-3 only: (the refusal or None, the OK line). The record of THIS checkout's commit
    in the experiment's evidence directory, checked against this checkout and THIS process (its
    Python, the SDK and the ``tradingbot`` it imported). Reads git and one file; no socket."""
    cfg = load_order_config(config_path)
    if cfg.experiment.name != PAPER_TEST_3_PLAN.experiment:
        return None, ""  # another experiment: its own stage names refuse this one's
    try:
        commit = BUILD.current_build(BUILD.REPO)["commit"]
        path = evidence_dir(cfg) / f"build-{commit}.json"
        record = BUILD.read_record(path)
    except BUILD.BuildRefused as exc:
        return f"{exc} (record the build first: the runbook)", ""
    problems = BUILD.check_record(record, BUILD.REPO, datetime.now(UTC), BUILD.runtime_facts())
    if problems:
        return "; ".join(problems), ""
    return None, (f"build: OK {record['commit']} (record {path}); suite completed "
                  f"{record['suite_completed_at_new_york']}: {record['suite_last_line']}")


# the repeatable TLT session: its steps; every probe needs a passing check of the build (B3)
SESSION_STEPS = TP.STEPS


def session_build_check(config_path) -> tuple[str | None, str]:
    """The repeatable TLT session, before EVERY probe: the record of THIS checkout's commit in
    TODAY's session evidence directory, checked as for paper-test-3's order stages (this
    checkout, this process). Reads git and one file; no socket."""
    cfg = load_order_config(config_path)
    now = datetime.now(UTC)
    try:
        commit = BUILD.current_build(BUILD.REPO)["commit"]
        path = TS.evidence_dir(cfg, TP.new_york_date(now)) / f"build-{commit}.json"
        record = BUILD.read_record(path)
    except BUILD.BuildRefused as exc:
        return f"{exc} (record the build first: the runbook)", ""
    problems = BUILD.check_record(record, BUILD.REPO, now, BUILD.runtime_facts())
    if problems:
        return "; ".join(problems), ""
    return None, (f"build: OK {record['commit']} (record {path}); suite completed "
                  f"{record['suite_completed_at_new_york']}: {record['suite_last_line']}")


def _is_session_type(config_path) -> bool:
    """True only when the config loads and names the repeatable session type (a config that does
    not load is left to the experiments' own path, which reports it as before)."""
    try:
        return bool(load_order_config(config_path).experiment.daily)
    except Exception:  # noqa: BLE001 - reported by the experiments' path
        return False


def _session_main(args) -> int:
    name = load_order_config(args.config).experiment
    if not name.daily:
        print(f"refused (nothing was sent): {args.stage} is a step of the repeatable TLT session; "
              f"this config names the experiment {name.name}", file=sys.stderr)
        return 2
    if args.stage != ABORT and (args.session_date is None or args.probes is None):
        print(f"refused (nothing was sent): {args.stage} needs --session-date YYYY-MM-DD and "
              "--probes P1,... (the plan sealed into the session's journal)", file=sys.stderr)
        return 2
    if args.stage in TP.PROBES:
        refusal, ok = session_build_check(args.config)
        if refusal is not None:
            print(f"refused (nothing was sent): BUILD REFUSED: {refusal}", file=sys.stderr)
            return 2
        print(ok)
    try:
        if args.stage == ABORT:
            evidence, path = TS.run_abort(args.config)
        else:
            evidence, path = TS.run_step(args.stage, args.config,
                                         session_date=args.session_date, probes=args.probes)
    except StageRefused as exc:
        print(f"refused (nothing was sent): {exc}", file=sys.stderr)
        return 2
    verdict = ("PASSED" if evidence.get("passed") else
               "HALTED (the session is ENDED)" if evidence.get("halt") else "FAILED")
    print(f"{evidence.get('step')}: {verdict} [{evidence.get('result')}]"
          + (f" - {evidence['why_failed']}" if evidence.get("why_failed") else "")
          + (f" - {evidence['error']}" if evidence.get("error") else ""))
    print(f"submissions: {evidence.get('submissions_before')} -> "
          f"{evidence.get('submissions_after')}")
    for row in evidence.get("probe_table") or ():
        print(f"  {row['probe']}: {row['verdict']} ({row.get('result')})"
              + "".join(f"\n      {k}: {v}" for k, v in (row.get("lines") or {}).items()))
    print(f"evidence: {path}")
    return 0 if evidence.get("passed") else 1

# Text only. CI has no ibapi, so the order-path tests are skipped there.
SUITE_REMINDER = (
    "REQUIRED before stage 2 and again before stage 3: run the full test suite locally WITH the "
    "SDK (ibapi installed, TRADINGBOT_BLOCK_IBAPI unset) at the exact commit you will run, and "
    "record the commit and the passed/skipped counts in the evidence directory "
    "(docs/IBKR_PAPER_ORDERS.md, staged runbook).")
# paper-test-3: the owner's rule of 1 December 2026 replaces the suite before each stage.
SUITE_REMINDER_3 = (
    "paper-test-3: ONE full suite WITH the SDK, run and recorded by "
    "scripts/ibkr_paper_build_record.py record in the session's clean pinned checkout, completed "
    "after the previous session's close and before today's open; stages 2, 3 and 4 refuse to "
    "start without a passing check of that record (docs/IBKR_PAPER_ORDERS.md, paper-test-3 "
    "runbook).")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("stage", choices=[*ALL_STAGES, *SESSION_STEPS, ABORT])
    parser.add_argument("--config", default=str(DEFAULT_ORDER_CONFIG_PATH),
                        help=f"private order config (default {DEFAULT_ORDER_CONFIG_PATH})")
    parser.add_argument("--session-date", default=None,
                        help="the repeatable TLT session only: its New York date, YYYY-MM-DD")
    parser.add_argument("--probes", default=None,
                        help="the repeatable TLT session only: its plan, e.g. P1,P3,P5,P4")
    args = parser.parse_args(argv)
    if args.stage in SESSION_STEPS or (args.stage == ABORT and _is_session_type(args.config)):
        return _session_main(args)
    if args.session_date is not None or args.probes is not None:
        print("refused (nothing was sent): --session-date and --probes belong to the steps of "
              "the repeatable TLT session", file=sys.stderr)
        return 2
    if args.stage in P3_ORDER_STAGES:
        refusal, ok = build_check(args.config)
        if refusal is not None:
            print(f"refused (nothing was sent): BUILD REFUSED: {refusal}", file=sys.stderr)
            return 2
        if ok:
            print(ok)
    try:
        evidence, path = run_stage(args.stage, args.config)
    except StageRefused as exc:
        print(f"refused (nothing was sent): {exc}", file=sys.stderr)
        return 2
    verdict = "PASSED" if evidence.get("passed") else "FAILED"
    print(f"{args.stage}: {verdict}" + (f" - {evidence['why_failed']}"
                                        if evidence.get("why_failed") else "")
          + (f" - {evidence['error']}" if evidence.get("error") else ""))
    print(f"submissions: {evidence.get('submissions_before')} -> "
          f"{evidence.get('submissions_after')}")
    print(f"evidence: {path}")
    if args.stage == "stage1-lookups":
        print(SUITE_REMINDER_3 if evidence.get("experiment") == "paper-test-3" else SUITE_REMINDER)
    return 0 if evidence.get("passed") else 1


if __name__ == "__main__":
    sys.exit(main())
