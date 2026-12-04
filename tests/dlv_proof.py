"""THE DELIVERY-TO-PAPER PROOF (DECIDED 76, 78), offline: nothing here is authorized to run against
a broker or against the real delivery. Invented posts, the collector's FAKE delivery, a FAKE SDK
session; no socket is opened, no port is bound, no real post, token, config or sealed reading is
read, and the real collector is never started.

    TRADINGBOT_SP500_TOOLS=<workspace>/eval_tools/sp500 PYTHONPATH=src \
        python tests/dlv_proof.py OUT_DIR [--tools <folder>] [--json FILE] [--product-timings]

OPT-IN, AND GUARDED (the review of 1a02580, B1, and of fa675df, round 2). The collector's code is
private: the proof runs it only when its folder is NAMED (``TRADINGBOT_SP500_TOOLS``, or
``--tools`` here), never one found by walking up from the repository; without it a default
``pytest`` run skips the proof. Each collector step runs in its own process under two guards:
(1) THE BACKSTOP, an audit hook installed before anything of the collector is imported
(``write_guard``): every write-open, creation, rename, removal, permission change or database
connection whose path does not resolve under the step's scratch root is refused and the step exits
3 (``COLLECTOR_REFUSED code=WRITE_OUTSIDE_SCRATCH_ROOT``), and so is every process it would start
(``COLLECTOR_REFUSED code=PROCESS_REFUSED``: a child is not hooked); its temporary files go inside that root;
(2) the paths the collector NAMES (``paths()``, its setup's token and client files, the allowance
marker) must resolve under the root (``outside_root``; ``PATH_OUTSIDE_SCRATCH_ROOT``), checked
before its starting point or a delivery is written, and a name the guard expects but cannot find
refuses the step (``SETUP_PATH_UNKNOWN``) instead of skipping its check. What the backstop cannot
see: what Python does not audit (``stat``, ``flock``, ``mmap``) and writes by native code outside
Python's own file calls.

The ONE reader of the publisher's timeline is the S&P 500 record's collector
(``eval_tools/sp500/collect.py``, in the workspace, outside this repository). It runs here in its
OWN process, on its own product pin, exactly as its tests drive it (``tests/test_collect.py``'s
``setup_config`` in a scratch test root, ``collect.set_start`` and ``collect.run`` with the
invented ``FakeX`` transport, its simulated crash between a write and its commit). Its ordinary
handoff is its private delivery file. The paper runtime (mode "paper", ``paper-runtime-1``, its
own assembly ``runtime.app.build_service`` through ``tests/r2p_harness.py``, the fake SDK session)
follows that file (``[source] format = "sp500_delivery"``, ``runtime.sources.DeliveryFileSource``).

Every run starts from the SAME invented opening post at the same invented moments (publication,
the collector's poll), so its post id, the idea it opens and its order references are the same in
every run. The runtime's clock stands still while the collector's process runs and is only moved
forward to the next fixed moment (never back), so nothing here depends on the machine's load.

THE OWNER'S SEQUENCE (DECIDED 76), printed as evidence (ids, times, codes and counts only; never a
post's text, never a level or a price):

1. the invented opening post (a long in the S&P 500 with a reference level, a stop and a target)
   is delivered by the fake delivery through the collector's ordinary handoff;
2. the paper runtime takes it from that handoff: the post id and the publication time at the
   delivery, at the interpreter and in the runtime's journal, equal;
3. the one-share entry and its two index-fired exits at the fake broker, protection CONFIRMED
   from the broker's echo;
4. the final position reconciled: run A to the index-fired stop, run B to a publisher close
   delivered the same way; ledger and broker flat, nothing working;
5. (run B) the same post redelivered across a restart of the collector (the fake serves it again:
   the collector writes nothing) and of the runtime (a crash after its decision, before its
   cursor moved: the runtime is handed it again): zero additional orders, the submission journal
   unchanged, one decision.

THE OWNER'S COMPARISON (DECIDED 78 point 1): the same NEXT instruction, a full close and a
reduction, delivered the same way after a CLEAN run and after the crash-and-redelivery of run B
(four runs: B is the redelivered close). Compared field by field, CLEAN against REDELIVERED: the
interpreter's reading (codes), the gateway's decision and quantity, the frames, cancels and
submissions it causes, and the final position in the ledger and at the fake broker. One line per
field, EQUAL or DIFFERS. Each run also prints the age of every quote read the core made while it
executed the instruction, beside the policy's ``max_quote_age_seconds``, and the load average.

``--product-timings``: every run with every order-session timing the product's own and the
binding's own index window (``PaperRun(product_timings=True)``, the reviewed correction's harness),
the index printing every second, and each next instruction decided with the clock unpinned, as in a
session (the opening stays pinned, as in the connection's own proofs). One attempt per run: a
refusal is the first failing step, never repeated and never marked expected.

Exit 0 and ``RESULT: THE RUN EVIDENCE``; otherwise ``FIRST FAILING STEP: <step>`` with the reason
and, for an exception, the ``file:line`` it came from.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import traceback
from datetime import UTC, datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
AUTHOR = "1000000000000000001"  # invented: the collector's tests' own publisher id
# Wednesday 9 December 2026, 10:00 New York: inside the record window, the setup's regular hours,
# after the paper mapping's approval time. The fixed moments of every run:
T0 = datetime(2026, 12, 9, 15, 0, tzinfo=UTC)
SECONDS = timedelta(seconds=1)
COLLECTOR_START = T0 - 60 * SECONDS  # the collector's starting point (no request after 14:30)
OPENING_PUBLISHED = T0 + 1 * SECONDS
OPENING_POLLED = T0 + 3 * SECONDS  # the collector's poll: the receipt time
OPENING_DECIDED = T0 + 4 * SECONDS  # the runtime's deciding cycle
REDELIVERY_POLLED = T0 + 7 * SECONDS  # run B: the collector's restart
REDELIVERY_DECIDED = T0 + 8 * SECONDS  # run B: the runtime's restart
NEXT_PUBLISHED = T0 + 60 * SECONDS  # the next instruction (close or reduction)
NEXT_POLLED = T0 + 62 * SECONDS
NEXT_DECIDED = T0 + 63 * SECONDS
FINAL_POLLED = T0 + 90 * SECONDS  # both restart once more at the end
# The next instructions (INVENTED; the shipped interpreter reads the second as a REDUCE of half).
REDUCE_TEXT = "Selling half of our $SPX long here."


TOOLS_ENV = "TRADINGBOT_SP500_TOOLS"
# Why a default run skips the proof (the review of 1a02580, B1): the collector's code is private and
# runs only when its folder is NAMED; nothing is ever discovered by walking up from the repository.
NOT_NAMED = (f"{TOOLS_ENV} is not set: the proof runs the private S&P 500 collector's code only "
             "when its folder is named (opt-in); a default run never looks for it")


def find_tools() -> Path | None:
    """The collector's folder, ONLY when ``TRADINGBOT_SP500_TOOLS`` names it (a folder holding its
    ``collect.py``); otherwise None. Never discovered from the repository's parents (B1)."""
    env = os.environ.get(TOOLS_ENV)
    if not env:
        return None
    folder = Path(env)
    return folder if (folder / "collect.py").is_file() else None


def outside_root(root: Path, named: dict) -> list[str]:
    """THE GUARD (B1): the names of the paths that do NOT resolve under the scratch ``root``,
    every symlink resolved (``os.path.realpath``), the root's own included. A path not yet created
    resolves through its existing parents. Empty: every path lies under the root. Names only,
    never a path (the root of a real record must not be printed)."""
    base = os.path.realpath(root)
    out = []
    for name, value in named.items():
        if not isinstance(value, (str, os.PathLike)):
            continue  # a flag (``paths()["test"]``), not a path
        real = os.path.realpath(value)
        if real != base and not real.startswith(base + os.sep):
            out.append(name)
    return out


# ============================================================================= the collector's role


class _NoNetwork(OSError):
    pass


def _refuse(*args, **kwargs):
    raise _NoNetwork("no network and no port in the delivery proof")


PATH_REFUSED = "COLLECTOR_REFUSED code=PATH_OUTSIDE_SCRATCH_ROOT"
WRITE_REFUSED = "COLLECTOR_REFUSED code=WRITE_OUTSIDE_SCRATCH_ROOT"
UNKNOWN_REFUSED = "COLLECTOR_REFUSED code=SETUP_PATH_UNKNOWN"
# Python's audit events that write, create, move or remove a path (the backstop's scope).
_WRITE_EVENTS = frozenset({"os.mkdir", "os.rename", "os.remove", "os.rmdir", "os.chmod",
                           "os.chown", "os.truncate", "os.link", "os.symlink", "os.utime",
                           "shutil.copyfile", "shutil.copytree", "shutil.move", "shutil.rmtree",
                           "sqlite3.connect"})
_TWO_PATHS = frozenset({"os.rename", "os.link", "os.symlink", "shutil.copyfile",
                        "shutil.copytree", "shutil.move"})
_OPEN_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC
# N7 (the review of d68dd24): Python's audit events that start a process. A child process is not
# hooked, so the backstop refuses every one, wherever it would run.
PROCESS_REFUSED = "COLLECTOR_REFUSED code=PROCESS_REFUSED"
_PROCESS_EVENTS = frozenset({"subprocess.Popen", "os.system", "os.exec", "os.posix_spawn",
                             "os.spawn", "os.fork", "os.forkpty", "pty.spawn", "os.startfile"})


def write_guard(root: Path, refusals: list):
    """THE BACKSTOP (the review of fa675df, round 2): an audit hook for the collector's process,
    installed before anything of the collector is imported. Every write-open, creation, rename,
    removal, permission change or database connection whose path does not resolve under the
    scratch ``root`` (symlinks resolved) is refused (``PermissionError``) and named by its audit
    event (never its path); so is every process it would start (N7, the review of d68dd24:
    ``subprocess``, ``os.system``, ``exec``, ``posix_spawn``, ``spawn``, ``fork``), since a child
    process is not hooked (``PROCESS_REFUSED``). ``refusals`` records each, so a step whose code
    caught the error still exits 3."""
    base = os.path.realpath(root)

    def written(event: str, args: tuple) -> list:
        if event == "open":
            path, mode, flags = (tuple(args) + (None, None, None))[:3]
            writes = (isinstance(mode, str) and any(c in mode for c in "wax+")) or (
                isinstance(flags, int) and bool(flags & _OPEN_WRITE_FLAGS))
            return [path] if writes else []
        if event in _TWO_PATHS:
            return list(args[:2])
        return list(args[:1]) if event in _WRITE_EVENTS else []

    def hook(event: str, args: tuple) -> None:
        if event in _PROCESS_EVENTS:  # N7: no process of the collector's, inside the root or not
            refusals.append(event)
            print(f"{PROCESS_REFUSED} event={event}", flush=True)
            raise PermissionError(PROCESS_REFUSED)
        for path in written(event, args):
            if not isinstance(path, (str, bytes, os.PathLike)):
                continue  # a descriptor: its path was checked when it was opened
            real = os.path.realpath(os.fsdecode(path))
            if real != base and not real.startswith(base + os.sep) and real != os.devnull:
                refusals.append(event)
                print(f"{WRITE_REFUSED} event={event}", flush=True)
                raise PermissionError(WRITE_REFUSED)

    return hook


def _collector_role(tools: Path, step: dict) -> int:
    """ONE step of the collector's ordinary code path, in its own process, on the fake delivery
    (``FakeX.from_file(<test root>/fake_x.json)``: the collector's own test-mode transport).

    THE BACKSTOP (the review of fa675df, round 2): ``write_guard``'s audit hook is installed
    before the collector's first module is imported, so no write of its Python code outside the
    scratch root happens, from the import on (``WRITE_OUTSIDE_SCRATCH_ROOT``, exit 3).

    THE GUARD (B1): that every path stays in the scratch root is a contract of the collector's
    private code (its ``paths()`` honouring ``SP500_FOLLOW_TEST_ROOT``), which this repository does
    not pin. Everything ``paths()`` returns must resolve under the scratch root before the setup
    runs; after the setup, before its starting point or a delivery is written, so must the
    config's token and client files and the allowance marker it names. A name the guard expects
    but cannot find (no ``allowance_path``, no ``token_file`` or ``client_file`` key) refuses the
    step (``SETUP_PATH_UNKNOWN``). The collector's import, ``paths()`` and setup run before those
    checks; the backstop covers them. A refusal prints ``COLLECTOR_REFUSED code=...`` with names
    or an event (never a path) and exits 3."""
    import socket

    for name in ("connect", "connect_ex", "bind"):
        setattr(socket.socket, name, _refuse)
    socket.create_connection = _refuse
    root = Path(os.environ["SP500_FOLLOW_TEST_ROOT"])
    if root.is_symlink() or not root.is_dir():
        print(f"{PATH_REFUSED} names=scratch_root (not a real folder)")
        return 3
    refusals: list[str] = []
    sys.addaudithook(write_guard(root, refusals))  # before anything of the collector is imported
    try:
        return _collector_step(tools, root, step, refusals)
    except PermissionError:
        if refusals:  # the backstop refused a write; its line is printed
            return 3
        raise


def _collector_step(tools: Path, root: Path, step: dict, refusals: list) -> int:
    sys.path[:] = [str(tools), str(tools / "tests")] + [
        p for p in sys.path if p and Path(p).resolve() != HERE]
    import collect as C  # first: it puts the collector's own product pin on the path
    from sp500_common import paths

    def refused(named: dict) -> bool:
        bad = outside_root(root, named)
        if bad:
            print(f"{PATH_REFUSED} names={','.join(bad)}")
        return bool(bad)

    def returned(cfg: dict, p: dict) -> dict | None:
        """The paths the setup names; None (refused, fail closed) when one cannot be found."""
        allowance = getattr(C, "allowance_path", None)
        unknown = [k for k in ("token_file", "client_file")
                   if not isinstance(cfg.get(k), (str, os.PathLike))]
        unknown += [] if callable(allowance) else ["allowance_path"]
        if unknown:
            print(f"{UNKNOWN_REFUSED} names={','.join(unknown)}")
            return None
        return {**p, "token_file": cfg["token_file"], "client_file": cfg["client_file"],
                "allowance": allowance(p)}

    if refusals or refused(paths()):  # before the setup or a delivery runs
        return 3
    from fake_x import FakeX
    from invented import Clock
    from test_collect import SimulatedCrash, setup_config

    clock = Clock(datetime.fromisoformat(step["now"]))
    fake = FakeX.from_file(root / "fake_x.json")
    if step["cmd"] == "setup":  # as test_collect.py: invented config, credentials, test allowance
        cfg, p = setup_config(root, token_expires_at=4102444800)
        named = returned(cfg, p)
        if refusals or named is None or refused(named):  # before the starting point
            return 3
        rc = C.set_start(cfg, p, transport=fake, clock=clock,
                         wall_time=lambda: clock().timestamp(), out=print)
    else:
        p = paths()
        cfg = C.load_config(p["config"], test=True)
        named = returned(cfg, p)
        if refusals or named is None or refused(named):  # before the delivery writes
            return 3
        crash = step.get("crash_after")
        crash_id = fake.posts[crash]["id"] if crash is not None else None

        def after_write(post):
            if post.post_id == crash_id:
                raise SimulatedCrash

        try:
            rc = C.run(cfg, p, transport=fake, clock=clock, wall_time=lambda: clock().timestamp(),
                       sleep=clock.advance, out=print, max_polls=1, after_write=after_write)
        except SimulatedCrash:
            print(f"COLLECTOR_CRASHED (simulated, as test_collect.py's T7) after writing "
                  f"post={crash_id}, before committing it")
            rc = 0
    counts = C.Counts(p["counts"], clock).today() if Path(p["counts"]).exists() else {}
    print(f"FAKE_DELIVERY timeline_requests={fake.timeline_requests} "
          f"token_requests={fake.token_requests} posts_served={fake.posts_served}")
    print("COLLECTOR_COUNTS " + " ".join(f"{k}={counts.get(k, 0)}" for k in C.Counts.KEYS))
    return 3 if refusals else rc  # a refused write the collector's code caught still fails


# ============================================================================= the proof


class StepFailed(Exception):
    def __init__(self, step: str, reason: str, where: str = ""):
        super().__init__(f"{step}: {reason}")
        self.step, self.reason, self.where = step, reason, where


class RuntimeCrash(BaseException):
    """The runtime process dying after its decision, before its cursor moved (nothing catches it)."""


def _where(exc: BaseException) -> str:
    frames = [f for f in traceback.extract_tb(exc.__traceback__)
              if "/src/tradingbot/" in f.filename or "/eval_tools/sp500/" in f.filename]
    f = frames[-1] if frames else None
    return f"{f.filename.split('/src/')[-1] if '/src/' in f.filename else f.filename}:{f.lineno}" \
        if f else ""


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _same_time(a: str, b: str) -> bool:
    return datetime.fromisoformat(a) == datetime.fromisoformat(b)


def _check(cond: bool, step: str, reason: str) -> None:
    if not cond:
        raise StepFailed(step, reason)


S1, S2 = "1. delivery through the collector", "2. the runtime takes it from the handoff"
S3 = "3. the one-share entry and its two index-fired exits, protection confirmed"
S4, S5 = "4. the final position reconciled", "5. the same post redelivered across a restart"
NEXT = "the next instruction delivered the same way"


class Proof:
    """One run: its own collector test root and its own paper runtime."""

    def __init__(self, out: Path, name: str, tools: Path, say, *,
                 product_timings: bool = False) -> None:
        self.name, self.tools, self.say = name, tools, say
        # the order session's and the binding's own timings (PaperRun(product_timings=True)), the
        # index printing every second, the next instruction decided unpinned (the wall clock runs
        # through it as in a session); the opening stays pinned, as the connection's own proofs
        self.product_timings = product_timings
        self.executing = None  # the action the core is executing (CLOSE, REDUCE, ...)
        self.exit_reads: list[dict] = []  # the binding's quote reads while the core executes
        self.dir = out / name
        self.collector_root = self.dir / "collector"
        self.collector_root.mkdir(mode=0o700, parents=True)
        self.spec = {"author_id": AUTHOR, "posts": []}
        self.run = None
        self.interpreted: list[dict] = []
        self.evidence: dict = {"run": name, "steps": {}}

    # ------------------------------------------------------------------ the collector
    @property
    def handoff(self) -> Path:
        return self.collector_root / "private" / "delivery.jsonl"

    def _write_spec(self) -> None:
        p = self.collector_root / "fake_x.json"
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self.spec, f)

    def collector(self, step: dict) -> list[str]:
        """One collector step in its own process; the runtime's clock stands still meanwhile."""
        import _clock

        self._write_spec()
        env = {k: v for k, v in os.environ.items()
               if k not in ("PYTHONPATH", "PYTEST_ADDOPTS", "PYTEST_PLUGINS")}
        tmp = self.collector_root / "tmp"  # its temporary files inside its root (the backstop)
        tmp.mkdir(mode=0o700, exist_ok=True)
        env.update(SP500_FOLLOW_TEST_ROOT=str(self.collector_root), TRADINGBOT_BLOCK_IBAPI="1",
                   PYTHONDONTWRITEBYTECODE="1", TMPDIR=str(tmp))
        paused = self.run is not None and _clock.ShiftedDatetime.paused is None
        if paused:
            _clock.pause()
        try:
            r = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--collector",
                                str(self.tools), json.dumps(step)], cwd=self.collector_root,
                               env=env, capture_output=True, text=True, check=False)
        finally:
            if paused:
                _clock.resume()
        lines = r.stdout.splitlines()
        for line in lines:
            self.say(f"    collector| {line}")
        if r.returncode != 0:
            refusal = [x for x in lines if x.startswith(PATH_REFUSED)]
            tail = refusal or r.stderr.strip().splitlines()[-1:] or ["(no message)"]
            raise StepFailed(S1, f"the collector step {step['cmd']} exited {r.returncode}: "
                                 f"{tail[0]}")
        return lines

    def publish(self, text: str, at: datetime) -> int:
        """The fake delivery publishes an invented post (it appears on the invented timeline)."""
        self.spec["posts"].append({"text": text, "at": at.isoformat()})
        return len(self.spec["posts"]) - 1

    def handoff_posts(self) -> list[dict]:
        """The handoff's POST lines, ids and times only (read as the owner: the private file)."""
        out = []
        for raw in self.handoff.read_bytes().split(b"\n")[:-1]:
            d = json.loads(raw)
            if d.get("kind") == "POST":
                out.append({k: d[k] for k in ("post_id", "source_id", "revision", "published_at",
                                              "revised_at", "received_at", "window")})
        return out

    def handoff_start_flags(self) -> list:
        """The ``test`` value of each START line of the handoff (codes only)."""
        return [d.get("test", "<missing>") for d in
                (json.loads(raw) for raw in self.handoff.read_bytes().split(b"\n")[:-1])
                if d.get("kind") == "START"]

    # ------------------------------------------------------------------ the runtime
    def at(self, moment: datetime) -> None:
        """The runtime's clock to ``moment``, never back (it may already be later)."""
        import _clock

        if self.run.clock() < moment:
            _clock.set_now(moment)

    def start_runtime(self) -> None:
        from r2p_harness import PaperRun

        # The collector runs in its test mode on the fake delivery (invented posts): the session
        # is a REHEARSAL (N3; without the mark the source stops at the first of its posts).
        source = {"kind": "replay", "file": str(self.handoff), "format": "sp500_delivery",
                  "expected_author_id": AUTHOR, "rehearsal": True}
        self.run = PaperRun(self.dir / "runtime", start=T0, source=source,
                            product_timings=self.product_timings)
        if self.product_timings:  # the index prints every second, as the connection's proofs
            from _ibkr_fake_tws_spx import ticker
            self.run.tws.index_ticker = ticker(self.run.tws, every=1.0, step=0.0, seconds=600.0)
        self._watch()

    def restart_runtime(self) -> None:
        self.run.restart()
        self._watch()

    def _watch(self) -> None:
        """Records what the interpreter returned for each post (ids, times and codes only), and
        the age of every quote read of the binding while the core executes an action (wrapped
        outside the paper coordinator, as the connection's own recorder)."""
        run, broker = self.run, self.run.service.broker
        execute, quote = run.service.coordinator.execute, broker.quote

        def executing(source, action, gate, *, now=None):
            self.executing = action.action.value
            try:
                return execute(source, action, gate, now=now)
            finally:
                self.executing = None

        def reading(contract):
            out = quote(contract)
            if self.executing is not None:
                self.exit_reads.append({"action": self.executing,
                                        "age": (run.clock() - out.received_at).total_seconds()})
            return out

        run.service.coordinator.execute = executing
        broker.quote = reading
        interp = self.run.service.interpreter
        original = interp.interpret

        def interpret(post):
            result = original(post)
            roles = {c.action_id: [m.role.value for m in c.prices]
                     for c in result.classifications}
            self.interpreted.append({
                "post_id": result.post_id, "source_id": result.source_id,
                "revision": result.revision, "published_at": _iso(result.published_at),
                "actions": [{"action": a.action.value, "timing": a.timing.value,
                             "market": a.source_market_symbol,
                             "side": a.position_side.value if a.position_side else None,
                             "idea": a.idea_reference, "fraction": a.close_fraction,
                             "level_roles": roles.get(a.action_id, [])}
                            for a in result.parsed.actions]})
            return result

        interp.interpret = interpret

    def crash_at_commit(self, post_id: str) -> None:
        source = self.run.service.source
        original = source.commit

        def commit(post):
            if post.post_id == post_id:
                source.commit = original
                raise RuntimeCrash
            return original(post)

        source.commit = commit

    def signals(self, post_id: str) -> list[dict]:
        return [s for s in self.run.service.store.signals() if s["post_id"] == post_id]

    def decisions(self, post_id: str) -> list[dict]:
        out = []
        for s in self.signals(post_id):
            for a in self.run.service.store.signal_actions(s["seq"]):
                if a["action"] not in (None, "NO_TRADE"):
                    out.append({"seq": s["seq"], "duplicate": s["duplicate"],
                                "action": a["action"], "status": a["status"],
                                "order_ref": a["order_ref"], "reasons": a["reasons"],
                                "gate_decided_at": a["gate_decided_at"]})
        return out

    def journal_entries(self) -> list[tuple]:
        return [(e["order_id"], e["kind"]) for e in self.run.session._counter.entries]

    def entry_intent(self):
        return next((i for i in self.run.service.coordinator.store.intents() if i.plan), None)

    def frames_lines(self, intent) -> list[str]:
        """The PLACE_ORDER frames at the fake session, levels and prices as codes only."""
        plan = json.loads(intent.plan) if intent is not None and intent.plan else {}
        lines = []
        for n, f in enumerate(self.run.frames(), 1):
            what = (f"FRAME {n}: PLACE_ORDER id {f['order_id']} {f['action']} {f['quantity']} "
                    f"{f['contract']} {f['type']} {f['tif']} parent {f['parent_id']} "
                    f"ref {f['order_ref']}")
            if f["limit"] is not None and "entry_limit" in plan and f["action"] == "BUY":
                same = abs(float(f["limit"]) - float(plan["entry_limit"])) < 1e-9
                what += f" limit={'THE_PLANS_ENTRY_LIMIT' if same else 'NOT_THE_PLANS_LIMIT'}"
            if f["oca_group"]:
                what += f" group {f['oca_group']} type {f['oca_type']}"
            for c in f["conditions"]:  # the gateway's plan records the post's own two levels
                which = "target" if c["is_more"] else "stop"
                level = plan.get(f"publisher_{which}")
                same = level is not None and abs(float(c["level"]) - float(level)) < 1e-9
                what += (f" WHEN index conId {c['index_con_id']} {c['exchange']} "
                         f"{'ABOVE' if c['is_more'] else 'BELOW'} "
                         f"{'THE_POSTS_' if same else 'NOT_THE_POSTS_'}{which.upper()}"
                         f" trigger method {c['trigger_method']}")
            lines.append(what)
        return lines

    def position(self) -> dict:
        """The position in the ledger and at the fake broker (codes and counts)."""
        run = self.run
        return {"ledger": run.ledger(), "broker": run.broker_position(),
                "working_at_broker": sorted(o for o, fo in run.tws.orders.items() if fo.working),
                "working_seen": [(r, s, (c or "").split(" ")[0]) for r, s, c in run.working()],
                "protection": run.protection(), "open_exceptions": run.open_exceptions()}

    def close(self) -> None:
        if self.run is not None:
            ticking = getattr(self.run.tws, "index_ticker", None)
            if ticking is not None:
                self.run.tws.ticking = False
                ticking.join(timeout=5)
            self.run.close()


# ----------------------------------------------------------------------------- the steps


def _delivery_and_decision(pr: Proof, say, *, redelivered: bool) -> dict:
    """Steps 1 and 2 (with the crashes of a redelivered run). Returns the delivered line."""
    from r2p_harness import ENTRY_TEXT

    say(f"  STEP 1 ({pr.name}): the collector's starting point, then the invented opening post")
    pr.collector({"cmd": "setup", "now": _iso(COLLECTOR_START)})
    _check(pr.handoff.exists() and oct(pr.handoff.stat().st_mode & 0o777) == "0o600", S1,
           "the collector wrote no private handoff (0600)")
    pr.start_runtime()  # the handoff exists: its digest at start is the session's input
    run = pr.run
    run.cycle()  # the runtime's first cycle: nothing to take yet
    index = pr.publish(ENTRY_TEXT, OPENING_PUBLISHED)
    out = pr.collector({"cmd": "deliver", "now": _iso(OPENING_POLLED),
                        "crash_after": index if redelivered else None})
    posts = pr.handoff_posts()
    _check(len(posts) == 1, S1, f"the handoff holds {len(posts)} POST lines, not 1")
    # N3 relies on it: the collector's own START line says its test mode (a real boolean)
    flags = pr.handoff_start_flags()
    _check(bool(flags) and all(f is True for f in flags), S1,
           f"the collector's START line(s) in its test mode carry test={flags}, not true")
    say(f"  COLLECTOR TEST MODE (N3): its START line(s) carry test={flags}")
    line = posts[0]
    _check(any(x.startswith(f"POST post={line['post_id']} ") for x in out), S1,
           "the collector printed no POST line for the delivered post")
    say(f"  DELIVERY (the handoff's POST line, as the collector wrote it): post_id="
        f"{line['post_id']} source_id={line['source_id']} revision={line['revision']} "
        f"published_at={line['published_at']} received_at={line['received_at']} "
        f"window={line['window']}")
    pr.evidence["steps"]["1"] = {"delivery": line, "collector_output": out}

    say(f"  STEP 2 ({pr.name}): the paper runtime's cycle takes it from the handoff")
    pr.at(OPENING_DECIDED)
    run.delivered()
    if redelivered:
        pr.crash_at_commit(line["post_id"])
        try:
            run.cycle()
            raise StepFailed(S2, "the simulated runtime crash did not happen")
        except RuntimeCrash:
            say(f"    runtime| RUNTIME_CRASHED (simulated) after deciding post={line['post_id']}, "
                "before its cursor moved past it")
    else:
        run.cycle()
    sig = pr.signals(line["post_id"])
    _check(len(sig) == 1, S2, f"the runtime journaled {len(sig)} signals for the post, not 1")
    seen = [x for x in pr.interpreted if x["post_id"] == line["post_id"]]
    _check(len(seen) == 1, S2, f"the interpreter saw the post {len(seen)} times, not once")
    intent = pr.entry_intent()
    j = sig[0]
    say(f"  INTERPRETER (what it returned): post_id={seen[0]['post_id']} source_id="
        f"{seen[0]['source_id']} revision={seen[0]['revision']} "
        f"published_at={seen[0]['published_at']}")
    say(f"  RUNTIME JOURNAL (signals, source {j['source_name']}): post_id={j['post_id']} "
        f"source_id={j['source_id']} revision={j['revision']} published_at={j['published_at']} "
        f"received_at={j['received_at']} provenance={j['provenance']} "
        f"decided_at={j['decided_at']} duplicate={j['duplicate']}")
    if intent is not None:
        say(f"  EXECUTION INTENT: ref={intent.order_ref} source_id={intent.source_id} "
            f"revision={intent.revision} source_published_at={_iso(intent.source_published_at)}")
    binding_pub = getattr(run.broker, "_published_at", None)
    if binding_pub is not None:
        say(f"  PAPER BINDING (the send deadline counts from): published_at={_iso(binding_pub)}")
    equal = (seen[0]["post_id"] == j["post_id"] == line["post_id"]
             and seen[0]["source_id"] == j["source_id"] == line["source_id"]
             and seen[0]["revision"] == j["revision"] == line["revision"]
             and _same_time(seen[0]["published_at"], line["published_at"])
             and _same_time(j["published_at"], line["published_at"])
             and _same_time(j["received_at"], line["received_at"])
             and not _same_time(j["received_at"], j["published_at"])
             and intent is not None and intent.source_id == line["source_id"]
             and _same_time(_iso(intent.source_published_at), line["published_at"])
             and binding_pub is not None and _same_time(_iso(binding_pub),
                                                         line["published_at"]))
    say(f"  EQUAL post id, revision and publication time at the delivery, the interpreter, the "
        f"journal, the intent and the binding; the receipt time kept as its own value: "
        f"{'YES' if equal else 'NO'}")
    _check(equal, S2, "the ids or times differ between the delivery and the runtime")
    d = pr.decisions(line["post_id"])
    for x in d:
        say(f"  DECISION: {x['action']} {x['status']} ref={x['order_ref']} "
            f"reasons={','.join(x['reasons'])}")
    _check(len(d) == 1 and d[0]["status"] == "EXECUTED", S2,
           f"the decision is {[(x['action'], x['status'], x['reasons']) for x in d]}")
    pr.evidence["steps"]["2"] = {"interpreter": seen[0], "journal": {
        k: j[k] for k in ("post_id", "source_id", "revision", "published_at", "received_at",
                          "provenance", "decided_at", "duplicate", "source_name")},
        "decision": d, "equal": equal}
    return line


def _redelivery(pr: Proof, say, line: dict) -> None:
    """Step 5: the collector restarts (the fake serves the post again), then the runtime (its
    cursor before the post: it is handed it again)."""
    pid, run = line["post_id"], pr.run
    frames_before, journal_before = run.frames(), pr.journal_entries()
    lines_before = pr.handoff_posts()
    say(f"  STEP 5 ({pr.name}): the collector restarts; the fake delivery serves the same post "
        "again")
    out_c = pr.collector({"cmd": "deliver", "now": _iso(REDELIVERY_POLLED)})
    counts = next(x for x in out_c if x.startswith("COLLECTOR_COUNTS "))
    _check("duplicates_skipped=1" in counts, S5,
           f"the collector did not skip the redelivered post: {counts}")
    _check(pr.handoff_posts() == lines_before, S5, "the handoff changed")
    say(f"  HANDOFF after the collector's restart: POST lines for post {pid}: "
        f"{sum(1 for x in pr.handoff_posts() if x['post_id'] == pid)} (unchanged)")
    say(f"  STEP 5 ({pr.name}): the runtime restarts; its cursor is before the post: handed it "
        "again")
    pr.restart_runtime()
    pr.at(REDELIVERY_DECIDED)
    run.delivered()
    run.cycle()
    sig, dec = pr.signals(pid), pr.decisions(pid)
    for x in dec:
        say(f"  DECISION ROW: seq={x['seq']} duplicate={x['duplicate']} {x['action']} "
            f"{x['status']} gate_decided_at={x['gate_decided_at']} "
            f"reasons={','.join(x['reasons'])}")
    say(f"  JOURNAL for post {pid}: signals={len(sig)} (duplicate flags "
        f"{[s['duplicate'] for s in sig]}); gateway passes="
        f"{sum(1 for x in dec if x['gate_decided_at'])}; frames {len(frames_before)} -> "
        f"{len(run.frames())}; submission journal {len(journal_before)} -> "
        f"{len(pr.journal_entries())} entries; interpreter saw it "
        f"{sum(1 for x in pr.interpreted if x['post_id'] == pid)} times")
    _check(run.frames() == frames_before, S5, "an additional frame reached the fake session")
    _check(pr.journal_entries() == journal_before, S5, "the submission journal changed")
    _check(sum(1 for s in sig if not s["duplicate"]) == 1, S5,
           "more than one decided (non-duplicate) signal for the post")
    _check(sum(1 for x in dec if x["gate_decided_at"]) == 1, S5,
           "the gateway decided the post more than once")
    pr.evidence["steps"]["5"] = {
        "collector_counts": counts, "signals": [s["duplicate"] for s in sig],
        "decisions": dec, "frames": len(run.frames()), "journal": len(pr.journal_entries())}


def _protection(pr: Proof, say) -> None:
    run = pr.run
    run.cycles(2)
    intent = pr.entry_intent()
    frames = run.frames()
    lines = pr.frames_lines(intent)
    for x in lines:
        say(f"  {x}")
    _check(len(frames) == 3, S3, f"{len(frames)} frames reached the fake session, not 3")
    _check("limit=THE_PLANS_ENTRY_LIMIT" in lines[0]
           and "BELOW THE_POSTS_STOP" in lines[1] and "ABOVE THE_POSTS_TARGET" in lines[2], S3,
           "the entry limit or an exit's level is not the plan's (the post's) own")
    entry, stop, target = frames
    _check((entry["action"], entry["quantity"], entry["type"]) == ("BUY", "1", "LMT"), S3,
           "the entry is not BUY 1 LMT")
    _check(all(f["action"] == "SELL" and f["quantity"] == "1" and f["type"] == "MKT"
               and len(f["conditions"]) == 1 and f["conditions"][0]["trigger_method"] == 2
               for f in (stop, target)), S3, "the exits are not two index-fired SELL 1 MKT")
    echo = (run.broker.echo_problems(stop["order_id"]),
            run.broker.echo_problems(target["order_id"]))
    pos = pr.position()
    say(f"  PROTECTION: protection={pos['protection']} working={pos['working_seen']} "
        f"ledger={pos['ledger']} broker={pos['broker']} echo differences stop={list(echo[0])} "
        f"target={list(echo[1])} submissions={run.submissions()}")
    _check(pos["protection"] == ["CONFIRMED"] and echo == ((), ()), S3,
           "protection is not CONFIRMED from the broker's echo")
    _check(pos["ledger"] == [1] and pos["broker"] == 1, S3, "the share is not held 1/1")
    pr.evidence["steps"]["3"] = {"frames": lines, "protection": pos["protection"],
                                 "submissions": run.submissions()}


def _flat(pr: Proof, say, label: str, *, strict: bool = True) -> dict:
    """The final position; ``strict``: not flat and reconciled is the failing step (otherwise it
    is reported: the production-stream-timing run shows what happens, nothing is worked around)."""
    run = pr.run
    rec = run.service.last_reconciliation
    sold = sum(int(float(ex.shares)) for _, ex in run.tws.execs if ex.side == "SLD")
    state = {**pr.position(), "reconciliation_clean": bool(rec and rec.clean),
             "discrepancies": len(rec.discrepancies) if rec else None, "sold": sold,
             "submissions": run.submissions(),
             "statuses": {oid: fo.status for oid, fo in sorted(run.tws.orders.items())}}
    state["flat"] = (state["ledger"] == [0] and state["broker"] == 0
                     and not state["working_at_broker"] and not state["working_seen"]
                     and state["reconciliation_clean"] and not state["discrepancies"]
                     and sold == 1)
    say(f"  {label}: {'FLAT' if state['flat'] else 'NOT FLAT'} ledger={state['ledger']} "
        f"broker={state['broker']} working at the broker={state['working_at_broker']} "
        f"reconciliation clean={state['reconciliation_clean']} "
        f"discrepancies={state['discrepancies']} sold={sold} submissions={state['submissions']} "
        f"order statuses={state['statuses']} protection={state['protection']} "
        f"open exceptions={state['open_exceptions']}")
    if strict:
        _check(state["flat"], S4, f"not flat and reconciled: {state}")
    return state


def _next_instruction(pr: Proof, say, then: str) -> dict:
    """The next instruction (a full close or a reduction), delivered the same way; returns the
    owner's comparison's fields (codes and counts only)."""
    from r2p_harness import CLOSE_TEXT

    run = pr.run
    before = {"frames": len(run.frames()), "cancels": run.tws.count("CANCEL_ORDER"),
              "submissions": run.submissions()}
    say(f"  NEXT ({pr.name}): the publisher's {then.lower()}, delivered the same way")
    pr.publish(CLOSE_TEXT if then == "CLOSE" else REDUCE_TEXT, NEXT_PUBLISHED)
    pr.collector({"cmd": "deliver", "now": _iso(NEXT_POLLED)})
    opening = pr.evidence["steps"]["1"]["delivery"]["post_id"]
    line = next(x for x in pr.handoff_posts() if x["post_id"] != opening)
    say(f"  DELIVERY ({then.lower()}): post_id={line['post_id']} published_at="
        f"{line['published_at']} received_at={line['received_at']}")
    pr.at(NEXT_DECIDED)
    if pr.product_timings:  # decided unpinned: the wall clock runs through it, as in a session
        run.pin_decisions = False
    pr.exit_reads.clear()
    load = os.getloadavg()
    run.delivered()
    run.cycle()
    run.cycles(2)
    limit = float(run.config.policy.max_quote_age_seconds)
    ages = [round(r["age"] * 1000) for r in pr.exit_reads if r["action"] == then]
    say(f"  READ AGES ({then.lower()}): {len(ages)} quote reads while the core executed it, aged "
        f"{ages} ms against [policy] max_quote_age_seconds {limit * 1000:.0f} ms"
        + (f" (room at the oldest {limit * 1000 - max(ages):.0f} ms)" if ages else "")
        + f"; load average before {[round(x, 2) for x in load]}, after "
          f"{[round(x, 2) for x in os.getloadavg()]}")
    pr.evidence["read_ages_ms"] = {"limit_ms": round(limit * 1000), "ages_ms": ages,
                                   "load_before": load, "load_after": os.getloadavg()}
    seen = [x for x in pr.interpreted if x["post_id"] == line["post_id"]]
    dec = [x for x in pr.decisions(line["post_id"]) if not x["duplicate"]]
    intents = [i for i in run.service.coordinator.store.intents()
               if i.source_id == line["source_id"]]
    reading = [a for x in seen for a in x["actions"]]
    fields = {
        "the interpreter's reading": reading,
        "the gateway's decision": [(x["action"], x["status"], x["reasons"]) for x in dec],
        "the quantity decided": sum(i.quantity for i in intents),
        "the order frames it causes": len(run.frames()) - before["frames"],
        "the cancels it causes": run.tws.count("CANCEL_ORDER") - before["cancels"],
        "the submissions it causes": run.submissions() - before["submissions"],
        "the held-signal exceptions it opens": sorted(
            (e["kind"], e["action_id"], e["resolved_at"] is None)
            for e in run.service.store.exceptions() if e["source_id"] == line["source_id"]),
        "the final position": pr.position(),
    }
    for x in dec:
        say(f"  DECISION ({then.lower()}): {x['action']} {x['status']} ref={x['order_ref']} "
            f"reasons={','.join(x['reasons'])}")
    say(f"  READING ({then.lower()}): {reading}")
    _check(len(seen) == 1 and len(dec) >= 1, NEXT,
           f"the instruction was read {len(seen)} times and decided {len(dec)} times")
    return {"line": line, "fields": fields}


def _final_restarts(pr: Proof, say, opening: str) -> None:
    """Both restart once more at the end: nothing new, nothing sent."""
    run = pr.run
    say(f"  FINAL ({pr.name}): both restart once more; nothing new")
    frames_end, journal_end = run.frames(), pr.journal_entries()
    pr.collector({"cmd": "deliver", "now": _iso(FINAL_POLLED)})
    pr.restart_runtime()
    run.cycles(2)
    _check(run.frames() == frames_end and pr.journal_entries() == journal_end, S5,
           "a restart at the end sent something")
    say(f"  AFTER THE FINAL RESTARTS: frames {len(run.frames())}, submission journal "
        f"{len(pr.journal_entries())} entries, decided signals for post {opening}: "
        f"{sum(1 for s in pr.signals(opening) if not s['duplicate'])}; paid reads: the fake "
        f"delivery only, the runtime made no timeline request (source "
        f"{run.service.source.name})")


def one_run(out: Path, tools: Path, say, *, name: str, redelivered: bool, then: str,
            product_timings: bool = False) -> dict:
    """One run from the invented opening post: ``redelivered`` crashes the collector after its
    write and the runtime after its decision, then restarts both (step 5); ``then`` is how it
    ends: "STOP" (an index print releases the stop), "CLOSE" or "REDUCE" (delivered)."""
    pr = Proof(out, name, tools, say, product_timings=product_timings)
    try:
        ending = {"STOP": "the index-fired stop", "CLOSE": "a publisher close",
                  "REDUCE": "a reduction"}[then]
        say(f"RUN {name}: {'crash-and-redelivery' if redelivered else 'clean'}, then {ending}")
        line = _delivery_and_decision(pr, say, redelivered=redelivered)
        if redelivered:
            _redelivery(pr, say, line)
        say(f"  STEP 3 ({name}): the entry and its exits at the fake broker")
        _protection(pr, say)
        if then == "STOP":
            say(f"  STEP 4 ({name}): an index print at or below the stop: the broker releases it")
            stop = pr.run.frames()[1]
            pr.run.tws.set_index(6649.0)  # invented: below the invented post's stop
            pr.run.cycles(3)
            _check(pr.run.tws.orders[stop["order_id"]].status == "Filled", S4,
                   "the stop was not released and filled")
            pr.evidence["steps"]["4"] = _flat(pr, say, "AFTER THE INDEX-FIRED STOP")
        else:
            pr.evidence["next"] = _next_instruction(pr, say, then)
            if then == "CLOSE":
                say(f"  CANCELS at the fake session: {pr.run.tws.count('CANCEL_ORDER')}; last "
                    f"frame: {pr.frames_lines(pr.entry_intent())[-1]}")
                pr.evidence["steps"]["4"] = _flat(pr, say, "AFTER THE PUBLISHER CLOSE")
            else:
                pos = pr.position()
                say(f"  KEPT (the reduction of one share): ledger={pos['ledger']} broker="
                    f"{pos['broker']} protection={pos['protection']} working={pos['working_seen']}")
        _final_restarts(pr, say, line["post_id"])
        return pr.evidence
    finally:
        pr.close()


def compare(clean: dict, redelivered: dict, then: str, say) -> list[tuple[str, bool]]:
    """The owner's comparison: one line per field, EQUAL or DIFFERS (codes and counts only)."""
    a, b = clean["next"], redelivered["next"]
    rows = [("the instruction's post id", a["line"]["post_id"] == b["line"]["post_id"],
             a["line"]["post_id"], b["line"]["post_id"])]
    for field in a["fields"]:
        x, y = a["fields"][field], b["fields"][field]
        rows.append((field, x == y, x, y))
    out = []
    for field, same, x, y in rows:
        say(f"  COMPARE {then} {field}: {'EQUAL' if same else 'DIFFERS'} (clean {x}; "
            f"redelivered {y})")
        out.append((field, same))
    return out


def run_proof(out: Path, tools: Path, say=print, *, product_timings: bool = False) -> dict:
    """The owner's sequence (runs A and B) and his comparison (B and three more runs). Raises
    StepFailed at the first failing step; a comparison that differs is reported, then raised.
    ``product_timings``: every run with every order-session timing the product's own and the
    binding's own index window (``PaperRun(product_timings=True)``), the index printing every
    second, each next instruction decided with the clock unpinned. One attempt each: a refusal is
    the first failing step (never repeated, never marked expected)."""
    import socket

    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    saved = socket.socket.bind
    socket.socket.bind = _refuse  # no port bound by anything in this process
    try:
        say(f"DELIVERY-TO-PAPER PROOF: collector {tools} (its own product pin, its own process, "
            f"the fake delivery); runtime {REPO} mode paper paper-runtime-1, the fake SDK session")
        if product_timings:
            from r2p_harness import PRODUCT_TIMINGS

            import tradingbot.ibkr_orders.runtime_binding as RB
            say(f"THE PRODUCT'S TIMINGS: the order session's {PRODUCT_TIMINGS}, the index read "
                f"window {RB.INDEX_STREAM_SECONDS} s; the index printing every second; every next "
                f"instruction decided with the clock unpinned; load average "
                f"{[round(x, 2) for x in os.getloadavg()]}")
        kw = {"product_timings": product_timings}
        ev = {"A": one_run(out, tools, say, name="A", redelivered=False, then="STOP", **kw),
              "B": one_run(out, tools, say, name="B", redelivered=True, then="CLOSE", **kw)}
        ev["CLEAN_CLOSE"] = one_run(out, tools, say, name="CLEAN_CLOSE", redelivered=False,
                                    then="CLOSE", **kw)
        ev["CLEAN_REDUCE"] = one_run(out, tools, say, name="CLEAN_REDUCE", redelivered=False,
                                     then="REDUCE", **kw)
        ev["REDELIVERED_REDUCE"] = one_run(out, tools, say, name="REDELIVERED_REDUCE",
                                           redelivered=True, then="REDUCE", **kw)
        say("THE OWNER'S COMPARISON: the same next instruction after a clean run and after "
            "crash-and-redelivery")
        ev["comparison"] = {
            "CLOSE": compare(ev["CLEAN_CLOSE"], ev["B"], "CLOSE", say),
            "REDUCE": compare(ev["CLEAN_REDUCE"], ev["REDELIVERED_REDUCE"], "REDUCE", say)}
        for r in ("B", "CLEAN_CLOSE"):
            ages = ev[r]["read_ages_ms"]
            say(f"  READ AGES OF THE CLOSE ({r}): {ages['ages_ms']} ms against the policy's "
                f"{ages['limit_ms']} ms")
        first = next(((k, f) for k, rows in ev["comparison"].items() for f, same in rows
                      if not same), None)
        if first is not None:
            raise StepFailed("the owner's comparison", f"{first[0]}: the first differing field is "
                                                       f"{first[1]}")
        return ev
    finally:
        socket.socket.bind = saved


def main(argv: list[str]) -> int:
    if argv[:1] == ["--collector"]:
        return _collector_role(Path(argv[1]), json.loads(argv[2]))
    if not argv:
        print(__doc__.split("\n\n")[1])
        return 2
    tools = Path(argv[argv.index("--tools") + 1]) if "--tools" in argv else find_tools()
    if tools is None:
        print(f"FIRST FAILING STEP: {S1}\n  {NOT_NAMED}; name its folder with {TOOLS_ENV} or "
              "--tools")
        return 1
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    timings = "--product-timings" in argv
    try:
        evidence = run_proof(Path(argv[0]), tools, product_timings=timings)
    except StepFailed as exc:
        print(f"FIRST FAILING STEP: {exc.step}\n  {exc.reason}"
              + (f"\n  at {exc.where}" if exc.where else ""))
        return 1
    except Exception as exc:  # noqa: BLE001 - the first failing step, by its code and file:line
        print(f"FIRST FAILING STEP: (an exception) {type(exc).__name__}: {exc}\n  at {_where(exc)}")
        traceback.print_exc()
        return 1
    which = " WITH THE PRODUCT'S TIMINGS" if timings else ""
    print(f"RESULT: THE RUN EVIDENCE{which}: "
          "steps 1 to 5 hold on the fake delivery and the fake SDK session (run A: the "
          "index-fired stop; run B: the redelivery across both restarts and the publisher close); "
          "the owner's comparison: every field EQUAL for the close and the reduction")
    if "--json" in argv:
        Path(argv[argv.index("--json") + 1]).write_text(json.dumps(evidence, indent=1,
                                                                   default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
