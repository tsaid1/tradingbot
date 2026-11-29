#!/usr/bin/env python3
"""Baseline versus the narrow HOLD-on-ambiguity candidate (openings and additions only) over every invented case, through the runtime service
in mock mode (tradingbot.interpreter_hold_eval). Invented text, SimBroker, temporary files, no network.

    PYTHONPATH=src TRADINGBOT_BLOCK_IBAPI=1 python scripts/compare_interpreter_hold.py \\
        [--identity-commit aa7a902] [--workers 6] [--out results.json] [--report report.md]

Each case runs twice on a fresh runtime (switch absent = baseline; ``[interpreter]
hold_possibly_not_own_entries = true`` = candidate), with its opener first when its context needs one.
``--identity-commit`` also runs the baseline on that commit's own ``src`` (extracted with ``git
archive``, read-only) and checks that every record -- reading, statuses, reasons, orders, position and
protective stop -- is identical to this tree's baseline. Prints the counts with their definitions, the
cases behind them, the disputed cases and the three traces, as Markdown.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
EVAL_FILE = REPO / "src" / "tradingbot" / "interpreter_hold_eval.py"
TRACES = [   # (title, case text, market for the extra run at the stated price, or None)
    ("(1) The negated addition (NEGATED_ENTRIES of both parked test files)",
     "$TLT: We are not adding to our long at $87.00.", "87.00"),
    ("(2) A genuine addition that should execute, and does in both",
     "$TLT: Adding to our long at $87.40, no change to the stop.", "87.40"),
    ("(3) A mixed post: a negated close and an explicit stop change in one sentence",
     "$TLT: We are not closing, raising our stop to $87.00.", None),
]


def _load_eval():
    spec = importlib.util.spec_from_file_location("interpreter_hold_eval", EVAL_FILE)
    if spec.name in sys.modules:
        return sys.modules[spec.name]
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod   # dataclasses look their module up by name
    spec.loader.exec_module(mod)
    return mod


def _baseline_on(commit: str, cases_file: Path, workers: int) -> list[dict]:
    """The baseline records computed by ``commit``'s own src (git archive into a temp folder)."""
    with tempfile.TemporaryDirectory(prefix="tb-hold-base-") as tmp:
        archive = Path(tmp) / "src.tar"
        subprocess.run(["git", "-C", str(REPO), "archive", "--format=tar", "-o", str(archive), commit, "src"],
                       check=True)
        with tarfile.open(archive) as tar:
            tar.extractall(tmp, filter="data")
        out = Path(tmp) / "baseline.json"
        env = {**os.environ, "PYTHONPATH": str(Path(tmp) / "src"), "TRADINGBOT_BLOCK_IBAPI": "1"}
        subprocess.run([sys.executable, __file__, "--internal-baseline", str(out), "--cases", str(cases_file),
                        "--workers", str(workers)], check=True, env=env)
        return json.loads(out.read_text())


def _internal_baseline(out: Path, cases_file: Path, workers: int) -> None:
    ev = _load_eval()
    import tradingbot  # the tree under test: must be the extracted commit
    assert str(Path(tradingbot.__file__).resolve()).startswith(str(out.parent.resolve())), tradingbot.__file__
    cases = ev.load_cases(cases_file)
    from concurrent.futures import ProcessPoolExecutor
    with ProcessPoolExecutor(max_workers=workers) as pool:
        records = list(pool.map(_baseline_one, cases, chunksize=4))
    out.write_text(json.dumps(records))


def _baseline_one(case: dict) -> dict:
    ev = _load_eval()
    return ev.run_case(case, hold=False)


def _row(title: str, r: dict, ev) -> str:
    return f"| {title} | {ev.summary(r)} | {', '.join(r['position_after']) or 'flat'} | " \
           f"{', '.join(r['stop_after']) or 'none'} |"


def _table(ev, name: str, text: str, r: dict, note: str = "") -> list[str]:
    lines = [f"**{name}**{note}", "", "| Step | Order released / hold | Position after | Protective stop after |",
             "|---|---|---|---|"]
    if r["opener"]:
        op = r["opener"]
        lines.append(f"| `{op['text']}` | {'ORDER ' + '; '.join(op['orders']) if op['orders'] else 'no order'}"
                     f" | {', '.join(r['position_before']) or 'flat'} | {', '.join(r['stop_before']) or 'none'} |")
    lines.append(_row(f"`{text}`", r, ev))
    return lines + ["", f"Reading: {'; '.join(r['reading'])}", ""]


def trace(ev, title: str, text: str, market: str | None, results: list[dict]) -> list[str]:
    rec = next((r for r in results if r["text"] == text), None)
    if rec is None:
        return [f"### {title}", "", f"(case not found: {text})", ""]
    lines = [f"### {title}", "", (f"Case {rec['id']} ({rec['class']}), context `{rec['context']}`. "
             "Market $88.50 (the comparison's market)."), ""]
    for name in ("baseline", "candidate"):
        lines += _table(ev, name.capitalize(), text, rec[name],
                        " (switch absent)" if name == "baseline" else " (`hold_possibly_not_own_entries = true`)")
    if market is not None:
        lines += [f"Same post with the market at its stated price, ${market} (after the opener filled at $88.50):", ""]
        case = {"context": rec["context"], "text": text}
        for name, hold in (("baseline", False), ("candidate", True)):
            lines += _table(ev, f"{name.capitalize()}, market ${market}", text, ev.run_case(case, hold=hold, market=market))
    return lines


def sensitivity(ev, results: list[dict]) -> list[str]:
    """Cases the baseline BLOCKs on the entry collar at $88.50, rerun with the market at the stated price."""
    import re
    rows = [r for r in results if any("ENTRY_PRICE_COLLAR" in a["reasons"] for a in r["baseline"]["actions"])]
    out = ["## Collar sensitivity", "", ("Cases whose stated entry is more than 1% from the $88.50 market are BLOCKED "
           "(ENTRY_PRICE_COLLAR) in both runs above. Rerun with the market at the stated price:"), "",
           "| Case | Class | Text | Baseline | Candidate | Counts |", "|---|---|---|---|---|---|"]
    for r in rows:
        m = re.search(r"at \$(\d+\.\d+)", r["text"])
        case = {"context": r["context"], "text": r["text"], "class": r["class"]}
        if m is None or r["context"] in ("long_qoil", "none_qoil", "long_zqx"):
            out.append(f"| {r['id']} | {r['class']} | `{r['text']}` | (no stated $TLT price) | | |")
            continue
        b, c = ev.run_case(case, hold=False, market=m.group(1)), ev.run_case(case, hold=True, market=m.group(1))
        out.append(f"| {r['id']} | {r['class']} | `{r['text']}` | {ev.summary(b)} | {ev.summary(c)} | "
                   f"{', '.join(ev.classify(case, b, c)) or '-'} |")
    return out + [""]


def report(ev, results: list[dict], identity: dict | None) -> str:
    out = ["# Interpreter HOLD candidate for openings and additions: comparison output", ""]
    classes = Counter(r["class"] for r in results)
    out += [(f"Cases: {len(results)} ({', '.join(f'{k} {v}' for k, v in sorted(classes.items()))}). "
            "Every case ran twice through the runtime service in mock mode."), ""]
    if identity is not None:
        out += [(f"Baseline identity against `{identity['commit']}`: {identity['identical']} of {identity['total']} "
                "records identical (reading, statuses, reasons, orders, position, protective stop).")]
        out += [f"- DIFFERENT: {d}" for d in identity["different"]] + [""]
    bad = [r["id"] for r in results for k in ("baseline", "candidate") if not r[k]["opener_ok"]]
    if bad:
        out += [f"Opener did not open in: {', '.join(bad)}", ""]
    buckets = Counter(b for r in results for b in r["buckets"])
    out += ["## Counts", "", "| Count | Number | Definition |", "|---|---|---|"]
    for key, definition in ev.DEFINITIONS.items():
        out.append(f"| {key} | {buckets.get(key, 0)} | {definition} |")
    out += [""]
    for key in ("wrong_prevented", "wrong_remaining", "wrong_introduced", "genuine_newly_held", "genuine_lost"):
        rows = [r for r in results if key in r["buckets"]]
        out += [f"### {key} ({len(rows)})", ""]
        out += [f"- {r['id']} [{r['class']}, {r['context']}] `{r['text']}` -- baseline: {ev.summary(r['baseline'])}"
                f"; candidate: {ev.summary(r['candidate'])}" for r in rows] or ["(none)"]
        out += [""]
    for cls in ("DISPUTED", "OTHER"):
        rows = [r for r in results if r["class"] == cls]
        out += [f"### {cls} cases, one by one ({len(rows)})", ""]
        out += [f"- {r['id']} [{r['context']}] `{r['text']}` -- baseline: {ev.summary(r['baseline'])}; "
                f"candidate: {ev.summary(r['candidate'])}" for r in rows] + [""]
    held_kinds = Counter()
    for r in results:
        if r["candidate"]["held"] and not r["baseline"]["held"]:
            held_kinds[r["class"]] += 1
    out += ["### Holds added by the candidate, by class", "",
            ", ".join(f"{k} {v}" for k, v in sorted(held_kinds.items())) or "(none)", ""]
    out += ["## Traces", ""]
    for title, text, market in TRACES:
        out += trace(ev, title, text, market, results)
    out += sensitivity(ev, results)
    return "\n".join(out) + "\n"


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--cases", type=Path, default=REPO / "fixtures" / "interpreter_hold" / "cases.json")
    p.add_argument("--workers", type=int, default=max(1, min(8, (os.cpu_count() or 2) - 1)))
    p.add_argument("--out", type=Path, help="write every per-case record as JSON")
    p.add_argument("--report", type=Path, help="write the Markdown report here (default: stdout)")
    p.add_argument("--identity-commit", help="also run the baseline on this commit's src and compare")
    p.add_argument("--internal-baseline", type=Path, help=argparse.SUPPRESS)
    args = p.parse_args(argv)
    if args.internal_baseline:
        _internal_baseline(args.internal_baseline, args.cases, args.workers)
        return 0
    from tradingbot import interpreter_hold_eval as ev  # this tree (PYTHONPATH=src)
    cases = ev.load_cases(args.cases)
    results = ev.compare(cases, workers=args.workers)
    identity = None
    if args.identity_commit:
        base = _baseline_on(args.identity_commit, args.cases, args.workers)
        different = [f"{r['id']} `{r['text']}`" for r, b in zip(results, base, strict=True) if r["baseline"] != b]
        identity = {"commit": args.identity_commit, "total": len(results),
                    "identical": len(results) - len(different), "different": different}
    if args.out:
        args.out.write_text(json.dumps({"identity": identity, "results": results}, indent=1,
                                       ensure_ascii=False) + "\n")
    text = report(ev, results, identity)
    if args.report:
        args.report.write_text(text)
    else:
        print(text)
    return 1 if identity and identity["different"] else 0


if __name__ == "__main__":
    sys.exit(main())
