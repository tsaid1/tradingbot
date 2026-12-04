#!/usr/bin/env python3
"""THE DELIVERY FILE'S PREFLIGHT (read-only; the review of d68dd24, section 8: what a session's
approval names). Puts the S&P 500 collector's delivery file through the delivery source's OWN
owner-only rule (``read_private_file``) and OWN parser (``runtime.sources.scan_delivery``, line by
line, exactly as ``DeliveryFileSource`` reads it), and prints CODES AND NUMBERS ONLY:

* the file: its size against the 16 MiB cap, its SHA-256, its lines, its longest line against the
  line cap, an unterminated last line (a write in progress);
* the lines by kind; whether every line passes and, if not, the first failing line's number and
  code, and the failing lines by code; the posts read, the same version again, the edits; the
  collector's test-mode runs; the ``tool_version`` and ``window`` values (as codes);
* the distribution of the id-time offsets (each post id's own time less the time its line gives,
  in seconds): count, minimum, percentiles 1, 5, 50, 95 and 99, maximum, the number negative and
  the number beyond the tolerance (``DELIVERY_ID_TIME_TOLERANCE_SECONDS``), for all ids, for the
  publication and for the edit time.

Never a post's text, id, author or time, and never the file's path. It writes nothing (no store,
no file, no bytecode), opens no socket and changes no state; it reads the one file it is given,
once. Running it on the real delivery file is the owner's decision.

    PYTHONPATH=src python -B scripts/dlv_preflight.py <delivery file> [--rehearsal] [--json]

``--rehearsal``: judge the collector's test-mode posts as a session marked a rehearsal would
(default: as a session on the publisher's own posts). Exit 0: every line passes and the file is
within the cap; 1: a line fails or the file is over the cap; 2: the file is refused or unreadable.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys

sys.dont_write_bytecode = True  # before the product is imported: nothing written under src

from tradingbot.runtime.sources import (
    DELIVERY_EVENT_KINDS,
    DELIVERY_ID_TIME_TOLERANCE_SECONDS,
    DELIVERY_MAX_FILE_BYTES,
    DELIVERY_MAX_LINE_BYTES,
    DELIVERY_QUIET_KINDS,
    DELIVERY_TEST_MODE_RUN_ENDED,
    PrivateFileError,
    _code_only,
    _delivery_source_post,
    id_time_pairs,
    read_private_file,
    scan_delivery,
    snowflake_time,
)

KNOWN_KINDS = ("POST", *sorted(DELIVERY_EVENT_KINDS | DELIVERY_QUIET_KINDS))
_MEASURED = re.compile(r":[+-]\d+\.\d+s$")  # a code's measured difference (ID_TIME_MISMATCH)


def _summary(values: list[float], tolerance: float) -> dict:
    if not values:
        return {"count": 0}
    v = sorted(values)

    def pct(p: float) -> float:
        return v[max(0, math.ceil(p / 100 * len(v)) - 1)]

    out = {"count": len(v), "min": v[0], "p1": pct(1), "p5": pct(5), "p50": pct(50),
           "p95": pct(95), "p99": pct(99), "max": v[-1]}
    out = {k: (round(x, 3) if isinstance(x, float) else x) for k, x in out.items()}
    return {**out, "negative": sum(x < 0 for x in v),
            "beyond_tolerance": sum(abs(x) > tolerance for x in v)}


def _offsets(record: dict) -> tuple[dict[str, list[float]], int]:
    """(the id-time offsets of one POST line by which time, the ids that cannot be compared)."""
    out: dict[str, list[float]] = {"publication": [], "edit": []}
    try:
        post = _delivery_source_post(record, expected_author_id=None)
    except Exception:  # noqa: BLE001 - a line the model does not take has no offsets
        return out, 0
    skipped = 0
    for name, pid, when in id_time_pairs(post):
        which = "edit" if post.revision != 1 and name == "post_id" else "publication"
        try:
            if when is None or not (pid.isascii() and pid.isdigit()):
                raise ValueError
            out[which].append((snowflake_time(pid) - when).total_seconds())
        except (ValueError, OverflowError):
            skipped += 1
    return out, skipped


def preflight(path: str, *, rehearsal: bool = False) -> tuple[int, dict]:
    """(exit code, report): the report holds codes and numbers only."""
    report: dict = {"session": "rehearsal" if rehearsal else "genuine (not a rehearsal)"}
    try:
        size = os.lstat(path).st_size
    except FileNotFoundError:
        return 2, {**report, "result": "REFUSED", "code": "FILE_MISSING"}
    except OSError as exc:
        return 2, {**report, "result": "REFUSED", "code": f"UNREADABLE:{type(exc).__name__}"}
    report["file"] = {"bytes": size, "cap_bytes": DELIVERY_MAX_FILE_BYTES,
                      "percent_of_cap": round(100 * size / DELIVERY_MAX_FILE_BYTES, 3)}
    if size > DELIVERY_MAX_FILE_BYTES:  # as the source: refused by its size, never read
        return 1, {**report, "result": "FAIL", "code": "FILE_TOO_LARGE"}
    try:
        data = read_private_file(path)
    except PrivateFileError:
        return 2, {**report, "result": "REFUSED", "code": "NOT_PRIVATE (the owner-only rule)"}
    except OSError as exc:
        return 2, {**report, "result": "REFUSED", "code": f"UNREADABLE:{type(exc).__name__}"}
    tail = data.rsplit(b"\n", 1)[-1] if data else b""
    report["file"].update({"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                           "lines": data.count(b"\n"),
                           "longest_line_bytes": max((len(x) for x in data.split(b"\n")),
                                                     default=0),
                           "line_cap_bytes": DELIVERY_MAX_LINE_BYTES,
                           "unterminated_tail_bytes": len(tail)})
    if len(data) > DELIVERY_MAX_FILE_BYTES:
        return 1, {**report, "result": "FAIL", "code": "FILE_TOO_LARGE"}
    kinds = dict.fromkeys((*KNOWN_KINDS, "BLANK", "NOT_A_DELIVERY_LINE"), 0)
    failing: dict[str, int] = {}
    first = None
    posts = {"read": 0, "same_version_again": 0, "edits": 0, "read_past": 0}
    ended_runs: set[int] = set()  # the START lines of the ended test-mode runs read past (F2)
    versions: dict[str, int] = {}
    windows: dict[str, int] = {}
    offsets: dict[str, list[float]] = {"publication": [], "edit": []}
    not_comparable = test_runs = 0
    for line in scan_delivery(data, expected_author_id=None, rehearsal=rehearsal):
        if line.blank:
            kinds["BLANK"] += 1
            continue
        record = line.record or {}
        known = line.kind if isinstance(line.kind, str) and line.kind in KNOWN_KINDS else None
        kinds[known or "NOT_A_DELIVERY_LINE"] += 1  # by the kind it declares; codes below
        if line.code is not None:
            key = _MEASURED.sub("", line.code)
            failing[key] = failing.get(key, 0) + 1
            first = first or {"line": line.index + 1, "code": line.code}
        if "tool_version" in record:
            v = str(_code_only(record["tool_version"]))
            versions[v] = versions.get(v, 0) + 1
        if known == "START" and record.get("test") is True:
            test_runs += 1
        if known == "POST":
            if "window" in record:
                w = str(_code_only(record["window"]))
                windows[w] = windows.get(w, 0) + 1
            if line.duplicate:
                posts["same_version_again"] += 1
                continue
            if line.read_past is not None:  # F2: a post of an ended test-mode run, passing
                posts["read_past"] += 1
                ended_runs.add(line.ref)
            elif line.post is not None and line.code is None:
                posts["read"] += 1
                posts["edits"] += line.post.revision != 1
            found, skipped = _offsets(record)
            for which, values in found.items():
                offsets[which] += values
            not_comparable += skipped
    tolerance = DELIVERY_ID_TIME_TOLERANCE_SECONDS
    report.update({
        "lines_by_kind": kinds, "posts": posts, "collector_test_mode_runs": test_runs,
        "ended_test_mode_runs": {"runs": len(ended_runs), "posts_read_past": posts["read_past"],
                                 "code": DELIVERY_TEST_MODE_RUN_ENDED},
        "every_line_passes": first is None, "first_failing_line": first,
        "failing_lines_by_code": failing, "tool_version": versions, "window": windows,
        "id_time_offsets_seconds": {
            "tolerance": tolerance, "test_mode_posts_included": True,
            "all": _summary(offsets["publication"] + offsets["edit"], tolerance),
            "publication": _summary(offsets["publication"], tolerance),
            "edit": _summary(offsets["edit"], tolerance),
            "not_comparable": not_comparable},
        "result": "PASS" if first is None else "FAIL"})
    return (0 if first is None else 1), report


def render(report: dict) -> list[str]:
    """The report as plain lines (codes and numbers only)."""
    out = ["DELIVERY FILE PREFLIGHT (read-only; codes and numbers only)",
           f"session judged as: {report['session']}"]
    f = report.get("file")
    if f:
        out.append(f"file: {f['bytes']} bytes of the {f['cap_bytes']}-byte cap "
                   f"({f['percent_of_cap']}%)" + (
                       f"; sha256 {f['sha256']}; {f['lines']} lines; longest line "
                       f"{f['longest_line_bytes']} bytes (line cap {f['line_cap_bytes']}); "
                       f"unterminated last line {f['unterminated_tail_bytes']} bytes"
                       if "sha256" in f else ""))
    if "lines_by_kind" not in report:
        out.append(f"RESULT: {report['result']} code={report['code']}")
        return out
    out.append("lines by kind: " + " ".join(f"{k}={n}" for k, n in report["lines_by_kind"]
                                             .items()))
    p = report["posts"]
    out.append(f"posts: {p['read']} read, {p['same_version_again']} the same version again, "
               f"{p['edits']} edits; collector test-mode runs: "
               f"{report['collector_test_mode_runs']}")
    e = report["ended_test_mode_runs"]
    out.append(f"ended test-mode runs: {e['runs']}, their posts read past and passing: "
               f"{e['posts_read_past']} (code {e['code']}; never acted on)")
    first = report["first_failing_line"]
    out.append("every line passes: YES" if first is None else
               f"every line passes: NO; first failing line {first['line']}, code {first['code']}"
               "; failing lines by code: " + " ".join(
                   f"{k}={n}" for k, n in sorted(report["failing_lines_by_code"].items())))
    out.append("tool_version: " + (" ".join(f"{k}={n}" for k, n in sorted(
        report["tool_version"].items())) or "-") + "; window: " + (" ".join(
            f"{k}={n}" for k, n in sorted(report["window"].items())) or "-"))
    o = report["id_time_offsets_seconds"]
    out.append(f"id-time offsets (seconds: the id's own time less the line's; tolerance "
               f"{o['tolerance']:g} s; a test-mode run's posts included):")
    for which in ("all", "publication", "edit"):
        out.append(f"  {which}: " + " ".join(f"{k} {v}" for k, v in o[which].items()))
    out.append(f"  not comparable: {o['not_comparable']}")
    out.append(f"RESULT: {report['result']}")
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("file", help="the delivery file (read only, once)")
    parser.add_argument("--rehearsal", action="store_true",
                        help="judge test-mode posts as a session marked a rehearsal would")
    parser.add_argument("--json", action="store_true", help="print the report as one JSON object")
    args = parser.parse_args(argv)
    code, report = preflight(args.file, rehearsal=args.rehearsal)
    if args.json:
        print(json.dumps(report, sort_keys=True))
    else:
        print("\n".join(render(report)))
    return code


if __name__ == "__main__":
    sys.exit(main())
