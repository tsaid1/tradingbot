"""The operator rehearsal (DECIDED 91), on the FAKE SDK session; requires the real ``ibapi``."""
# No socket, no private file, invented data only (the connection harness's own instruction texts).
#
# An operator session of paper-runtime-1 end to end with the PRODUCT'S timings and the clock
# unpinned (PaperRun(product_timings=True, pin_decisions=False, instructions="operator"); the fake
# index prints every second, as a market's index does). The service runs its own loop
# (run_forever, as scripts/run_service.py runs it) in a thread of its own, and the owner writes
# each line with the real writer script (scripts/paper_operator_line.py, its main, in this
# process, so that its stamp is the run's clock) while the service runs:
#
# 1. an opening, 2. a stop change, 3. a close (flat and reconciled); then the refusals:
# 4. a line read 91 s after it was written (written while the service's loop was stopped),
# 5. an edited file (the last line, already read, edited in place: the break is alerted at the
#    next poll; the next line the writer appends is refused),
# 6. a live line (in a new file, started with --new-file; the old one kept).
# The session's file is started first as the runbook starts it (--new-file: the writer's own file,
# its first record at line 1); the opening written again (4, 5) is meant: --again.
#
# For each line the test writes one "OPI REHEARSAL" line to the output: its stamp, when the service
# read it, what was sent for it, and its slack to the 90-second deadline (the stamp plus 90 s, less
# the moment of its last frame); for the opening also its send deadline's slack. Nothing here is
# repeated or marked xfail (the reviewer's rule for production-timing evidence): a refusal the
# product makes under load fails the test. (The details are comments, not the module's docstring:
# tests/_decision_corpus.py reads every string literal of the test modules as a post.)
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import threading
import time
from datetime import datetime, timedelta

import pytest

pytest.importorskip("ibapi")

from _ibkr_fake_tws_spx import ticker
from r2p_harness import CLOSE_TEXT, ENTRY_TEXT, REPO, STOP_MOVE_TEXT, PaperRun
from test_r2p_end_to_end import assert_flat_and_reconciled
from test_r2p_operator import toml_file

from tradingbot.ibkr_orders import runtime_binding as RB
from tradingbot.runtime import operator_lines as O
from tradingbot.runtime import paper as P

WAIT = 90.0  # s: the longest the owner waits here for the service to act on a line (bounded)
SIGNAL_AGE = timedelta(seconds=90)


def the_writer_script():
    spec = importlib.util.spec_from_file_location("paper_operator_line_script",
                                                  REPO / "scripts" / "paper_operator_line.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Loop:
    """The service's own loop in a thread of its own, stopped between two cycles."""

    def __init__(self, run: PaperRun) -> None:
        self.run, self.flag, self.error, self.thread = run, False, None, None

    def start(self) -> None:
        self.flag, self.error = False, None
        self.thread = threading.Thread(target=self._loop, name="service", daemon=True)
        self.thread.start()

    def _loop(self) -> None:
        try:
            self.run.service.run_forever(stop=lambda: self.flag)
        except BaseException as exc:  # noqa: BLE001 - reported by stop()
            self.error = exc

    def stop(self) -> None:
        self.flag = True
        self.thread.join(timeout=120)
        assert not self.thread.is_alive(), "the service's loop did not stop"
        assert self.error is None, repr(self.error)


def wait_for(what: str, condition, timeout: float = WAIT):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        out = condition()
        if out:
            return out
        time.sleep(0.1)
    raise AssertionError(f"not within {timeout:.0f} s: {what}")


def test_an_operator_session_end_to_end_with_the_products_timings(tmp_path, capsys):
    script = the_writer_script()
    with PaperRun(tmp_path, pin_decisions=False, product_timings=True,
                  instructions="operator") as run:
        assert RB.INDEX_STREAM_SECONDS == 2.0 and run.session._stream_settle_seconds == 1.0
        run.tws.index_ticker = ticker(run.tws, every=1.0, step=0.0, seconds=900.0)
        cfg = toml_file(run.raw, tmp_path / "runtime.toml")
        b, s = run.broker, run.session
        frames, cancels = [], []
        check, cancel = s.pre_send_check, s.cancel

        def pre_send(p, kind):
            frames.append({"wall": run.clock(), "kind": kind, "sending": b._sending})
            return check(p, kind)

        def cancelling(order_id, *args, **kw):
            cancels.append({"wall": run.clock(), "kind": "CANCEL", "sending": None})
            return cancel(order_id, *args, **kw)

        s.pre_send_check, s.cancel = pre_send, cancelling
        loop = Loop(run)
        rows: list[dict] = []
        # the session's file, as the runbook starts it before the start (the harness's empty file
        # is not the writer's own): one line, its first record
        run.posts.unlink()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            assert script.main(["--config", str(cfg), "--new-file"]) == 0

        def write(text: str, *args: str) -> dict:
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = script.main(["--config", str(cfg), *args, text])
            assert code == 0, err.getvalue()
            return json.loads(out.getvalue().splitlines()[0])

        def signal(sid):
            return next((r for r in run.service.store.signals() if r["source_id"] == sid), None)

        def refusal(sid):
            return next((e for e in run.service.store.events()
                         if e["event"] == P.OPERATOR_LINE_REFUSED
                         and e["detail"]["source_id"] == sid), None)

        def record(step: str, written: dict | None, sid: str, since: tuple[int, int]) -> dict:
            row = signal(sid)
            if row is not None:
                read = datetime.fromisoformat(row["decision_now"])
                (action,) = [a for a in run.service.store.signal_actions(row["seq"])
                             if a["action"] not in (None, "NO_TRADE")]
                outcome = f"{action['action']} {action['status']} {action['reasons'][-3:]}"
            else:
                event = refusal(sid)
                read = datetime.fromisoformat(event["at"])
                outcome = f"REFUSED {event['detail']['reason'][:96]}"
            stamp = datetime.fromisoformat(written["published_at"]) if written else None
            sent = sorted(frames[since[0]:] + cancels[since[1]:], key=lambda f: f["wall"])
            last = sent[-1]["wall"] if sent else None
            entry = {"step": step, "seq": written["seq"] if written else None,
                     "stamp": stamp.isoformat() if stamp else "(not the writer's)",
                     "read": read.isoformat(),
                     "read_after_ms": round((read - stamp).total_seconds() * 1000) if stamp else None,
                     "outcome": outcome,
                     "sent": [f["kind"] for f in sent],  # in the order they left
                     "slack_to_90s_ms": (round((stamp + SIGNAL_AGE - last).total_seconds() * 1000)
                                         if stamp and last else None)}
            openings = [f for f in sent if f["sending"] is not None]
            if openings:
                deadline, why = openings[-1]["sending"]
                entry["send_deadline_slack_ms"] = round(
                    (deadline - openings[-1]["wall"]).total_seconds() * 1000)
                entry["send_deadline"] = why
            rows.append(entry)
            return entry

        def mark() -> tuple[int, int]:
            return len(frames), len(cancels)

        try:
            loop.start()
            # ---------------------------------------------------- 1. the opening
            since = mark()
            w1 = write(ENTRY_TEXT)
            wait_for("the opening decided", lambda: signal(w1["source_id"]))
            r1 = record("1 opening", w1, w1["source_id"], since)
            assert r1["outcome"].startswith("OPEN EXECUTED"), run.explain()
            assert r1["sent"] == ["PARENT", "CHILD", "CHILD"], r1
            wait_for("protection confirmed", lambda: run.protection() == ["CONFIRMED"])
            # ---------------------------------------------------- 2. the stop change
            since = mark()
            w2 = write(STOP_MOVE_TEXT)
            wait_for("the stop change decided", lambda: signal(w2["source_id"]))
            r2 = record("2 stop change", w2, w2["source_id"], since)
            assert r2["outcome"].startswith("MODIFY EXECUTED"), run.explain()
            assert len(r2["sent"]) == 1
            # ---------------------------------------------------- 3. the close
            since = mark()
            w3 = write(CLOSE_TEXT)
            wait_for("the close decided", lambda: signal(w3["source_id"]))
            r3 = record("3 close", w3, w3["source_id"], since)
            assert r3["outcome"].startswith("CLOSE EXECUTED"), run.explain()
            assert r3["sent"] == ["CANCEL", "CANCEL", "SINGLE"], r3  # both exits first
            wait_for("flat", lambda: run.broker_position() == 0 and run.ledger() == [0])
            # ---------------------------------------------------- 4. read 91 s after it was written
            loop.stop()
            since = mark()
            w4 = write(ENTRY_TEXT, "--again")  # the opening again, meant: not a repeat by slip
            run.advance(91)
            loop.start()
            wait_for("the late line decided", lambda: signal(w4["source_id"]))
            r4 = record("4 written 91 s before it was read", w4, w4["source_id"], since)
            assert r4["outcome"] == "OPEN BLOCK ['SOURCE_STALE_OR_FUTURE']", r4
            assert r4["sent"] == [] and r4["read_after_ms"] >= 91000
            # ---------------------------------------------------- 5. an edited file
            head, last = run.posts.read_bytes()[:-1].rsplit(b"\n", 1)  # line 5 (the last) only
            run.posts.write_bytes(head + b"\n" + last.replace(b"We are", b"Wx are") + b"\n")
            wait_for("the break alerted", lambda: [k for k, _, _ in run.notifier.sent
                                                   if k == O.CHAIN_BROKEN])
            since = mark()
            w5 = write(ENTRY_TEXT, "--again")  # the file alone looks whole: its last line edited
            wait_for("the line after the edit refused", lambda: refusal(w5["source_id"]))
            r5 = record("5 after the edited line 5", w5, w5["source_id"], since)
            assert r5["outcome"].startswith(f"REFUSED {O.CHAIN_BROKEN}: line 5, already read")
            assert r5["sent"] == []
            # ---------------------------------------------------- 6. a live line, in a new file
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                assert script.main(["--config", str(cfg), "--new-file"]) == 0
            kept = json.loads(out.getvalue())["kept"]
            since = mark()
            sid = run.post(ENTRY_TEXT)  # the harness's live line, written by other means
            wait_for("the live line refused", lambda: refusal(sid))
            r6 = record("6 a live line (new file)", None, sid, since)
            assert r6["outcome"].startswith(
                f"REFUSED {P.LINE_NOT_OPERATOR}: provenance LIVE_API_USER_CONTEXT"), r6
            assert r6["sent"] == []
            loop.stop()
        finally:
            if loop.thread is not None and loop.thread.is_alive():
                loop.flag = True
                loop.thread.join(timeout=120)
            run.tws.ticking = False
            run.tws.index_ticker.join(timeout=5)
        # the whole session: flat, reconciled; what the fake broker received
        assert_flat_and_reconciled(run)
        assert run.submissions() == 5  # three frames of the opening, the amendment, the close
        assert run.tws.count("CANCEL_ORDER") == 2
        (new_file,) = [e["detail"] for e in run.service.store.events() if e["event"] == O.NEW_FILE]
        # the new file's first line is the writer's first record; the live line follows it
        assert new_file["file"] not in (None, w1["file"]) and new_file["old_file"] == w1["file"]
        assert (new_file["old_lines_read"], new_file["old_broken"]["line"]) == (6, 5)
        assert new_file["old_unread"] == []  # a broken file: no line of it left to read
        alerted = [k for k, _, _ in run.notifier.sent]
        assert alerted.count(O.NEW_FILE) == 1 and alerted.count(O.CHAIN_BROKEN) == 2
        assert alerted.count(P.OPERATOR_LINE_REFUSED) == 2  # lines 5 and the live line
        assert kept is not None
        with capsys.disabled():
            for r in rows:
                print(f"\nOPI REHEARSAL {json.dumps(r, sort_keys=True)}")
            print(f"\nOPI REHEARSAL kept file: {kept}; frames {len(frames)}, cancels "
                  f"{len(cancels)}, submissions {run.submissions()}; repeats 0, xfails 0")
