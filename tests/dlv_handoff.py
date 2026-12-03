"""TEST-ONLY: the S&P 500 collector's ordinary handoff (its private delivery file), INVENTED lines
written exactly as ``eval_tools/sp500/collect.py`` writes them (``post_line``, the event lines;
canonical JSON, one line each, 0600 in a 0700 folder). ``tests/test_dlv_source.py`` pins this
shape against the collector's own code whenever its folder is here; ``tests/dlv_proof.py`` drives
the collector itself. Invented data only; nothing here reads a real post.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

AUTHOR = "1000000000000000001"  # invented: the collector's tests' own publisher id
TOOL_VERSION = "sp500-follow/1"
SNOWFLAKE_EPOCH_MS = 1288834974657


def snowflake(dt: datetime, n: int = 1) -> str:
    """An X-style post id carrying ``dt`` (as the collector's fake delivery makes them)."""
    return str(((int(dt.timestamp() * 1000) - SNOWFLAKE_EPOCH_MS) << 22) + n)


def iso(dt: datetime | None) -> str | None:
    return None if dt is None else \
        dt.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def post_line(post_id: str, published: datetime, received: datetime, *, text: str,
              revision: int = 1, source_id: str | None = None, revised: datetime | None = None,
              verified: bool = True, complete: bool = True, window: str = "IN",
              repost: bool = False) -> dict:
    """One ``POST`` line, with the collector's ``post_line`` keys."""
    return {"kind": "POST", "source_id": source_id or post_id, "post_id": post_id,
            "revision": revision, "author_verified": verified, "text_complete": complete,
            "is_repost": repost, "published_at": iso(published), "revised_at": iso(revised),
            "received_at": iso(received), "window": window,
            "conversation_id": source_id or post_id, "links": [], "media": [], "text": text,
            "tool_version": TOOL_VERSION}


def event_line(kind: str, **fields) -> dict:
    """An event line (``START_POINT``, ``START``, ``STOP``, ``GAP``, ``GAP_END``)."""
    return {"kind": kind, **fields, "tool_version": TOOL_VERSION}


def canonical(line: dict) -> bytes:
    return json.dumps(line, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


class Handoff:
    """The private delivery file in ``<root>/private/`` (0700), the file 0600."""

    def __init__(self, root: Path) -> None:
        self.folder = Path(root) / "private"
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.folder, 0o700)
        self.path = self.folder / "delivery.jsonl"
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.close(fd)
        os.chmod(self.path, 0o600)

    def append(self, *lines: dict) -> None:
        self.append_raw(b"".join(canonical(x) + b"\n" for x in lines))

    def append_raw(self, data: bytes) -> None:
        """The collector's write (never recorded as the runtime's by ``opened_paths``)."""
        global _RECORDING
        recording, _RECORDING = _RECORDING, None
        try:
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND)
            try:
                os.write(fd, data)
            finally:
                os.close(fd)
        finally:
            _RECORDING = recording

    def source_table(self) -> dict:
        """The runtime config's ``[source]`` table that follows this file."""
        return {"kind": "replay", "file": str(self.path), "format": "sp500_delivery",
                "expected_author_id": AUTHOR}

    def review_files(self) -> dict[str, str]:
        """INVENTED files of the owner's sealed review and of the collector beside the delivery
        file, as the private root holds them (the record, its head, the collector's state, counts
        and lock, the follow and quote folders). Returns each file's SHA-256 by relative path."""
        files = {"record.jsonl": b'{"kind":"BASELINE","none":true,"seq":1}\n',
                 "record.jsonl.head": b"1:0000000000000000\n",
                 "state.json": b'{"x_timeline":{"since_id":"1"}}\n',
                 "counts.json": b'{"days":{}}\n', "collect.lock": b"",
                 "follow/2026-12-09.jsonl": b'{"kind":"FOLLOW"}\n',
                 "quotes/2026-12-09.jsonl": b'{"kind":"START"}\n'}
        for name, data in files.items():
            p = self.folder / name
            p.parent.mkdir(mode=0o700, exist_ok=True)
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, data)
            finally:
                os.close(fd)
        return self.digests()

    def digests(self) -> dict[str, str]:
        out = {}
        for p in sorted(self.folder.rglob("*")):
            if p.is_file() and p != self.path:
                out[str(p.relative_to(self.folder))] = hashlib.sha256(p.read_bytes()).hexdigest()
        return out


# ----------------------------------------------------------------------------- a stand-in collector

_STAND_IN = {
    "collect.py": '''"""INVENTED stand-in of the S&P 500 collector (tests only): the calls the proof's
collector role makes, writing one marker line per step into the delivery file paths() names."""
import json
from pathlib import Path


class Counts:
    KEYS = ("polls",)

    def __init__(self, path, clock):
        self.path = path

    def today(self):
        return {"polls": 1}


def allowance_path(p):
    return Path(p["config"]).parent / "allowance.json"


def load_config(path, test=False):
    return json.loads(Path(path).read_text())


def set_start(cfg, p, *, transport, clock, wall_time, out):
    Path(p["delivery"]).parent.mkdir(parents=True, exist_ok=True)
    with open(p["delivery"], "a") as f:
        f.write("STAND_IN START_POINT\\n")
    out("STAND_IN START_POINT written")
    return 0


def run(cfg, p, *, transport, clock, wall_time, sleep, out, max_polls, after_write):
    with open(p["delivery"], "a") as f:
        f.write("STAND_IN POST\\n")
    out("STAND_IN POST written")
    return 0
''',
    "sp500_common.py": '''import os
from pathlib import Path

PRIVATE = {private!r}  # None: the scratch root's own private folder
{import_code}


def paths():
    root = Path(os.environ["SP500_FOLLOW_TEST_ROOT"])
    private = Path(PRIVATE) if PRIVATE else root / "private"
    return {{"test": True, "private": private, "config": root / "config" / "collect.toml",
             "delivery": private / "delivery.jsonl", "state": private / "state.json",
             "counts": private / "counts.json", "lock": private / "collect.lock"}}
''',
    "fake_x.py": '''class FakeX:
    posts, timeline_requests, token_requests, posts_served = [], 0, 0, 0

    @classmethod
    def from_file(cls, path):
        return cls()
''',
    "tests/invented.py": '''class Clock:
    def __init__(self, start):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        pass
''',
    "tests/test_collect.py": '''import json
from pathlib import Path

from sp500_common import paths

TOKEN_FILE = {token_file!r}  # None: inside the scratch root


class SimulatedCrash(BaseException):
    pass


def setup_config(root, token_expires_at=0):
    root = Path(root)
    (root / "config").mkdir(exist_ok=True)
    (root / "creds").mkdir(exist_ok=True)
    cfg = {{"token_file": TOKEN_FILE or str(root / "creds" / "tokens.json"),
           "client_file": str(root / "creds" / "client.json")}}
    cfg = {{k: v for k, v in cfg.items() if k != {drop_key!r}}}
    (root / "config" / "collect.toml").write_text(json.dumps(cfg))
    return cfg, paths()
''',
}


def stand_in_collector(folder: Path, *, private: Path | None = None,
                       token_file: Path | None = None, import_code: str = "",
                       no_allowance: bool = False, drop_key: str | None = None,
                       start_code: str = "") -> Path:
    """An INVENTED collector folder (no private code) with the module names and calls the proof's
    collector role uses (``tests/dlv_proof.py``). ``private`` points its ``paths()`` private folder
    elsewhere; ``token_file`` makes its setup return a config naming that token file;
    ``import_code`` is one line its ``sp500_common`` runs when imported (before any guard of
    names can look); ``no_allowance`` leaves out its ``allowance_path``; ``drop_key`` leaves that
    key out of its setup's config; ``start_code`` is one line its ``set_start`` runs first (after
    every guard of names has looked)."""
    folder = Path(folder)
    for rel, text in _STAND_IN.items():
        p = folder / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if rel in ("sp500_common.py", "tests/test_collect.py"):
            text = text.format(private=None if private is None else str(private),
                               token_file=None if token_file is None else str(token_file),
                               import_code=import_code, drop_key=drop_key)
        if rel == "collect.py" and start_code:
            head = "def set_start(cfg, p, *, transport, clock, wall_time, out):\n"
            text = text.replace(head, head + "    " + start_code + "\n")
        if rel == "collect.py" and no_allowance:
            text = text.replace('def allowance_path(p):\n    return Path(p["config"]).parent / '
                                '"allowance.json"\n', "")
        p.write_text(text, encoding="utf-8")
    return folder


# ----------------------------------------------------------------------------- what is opened

# Python's audit events that name a path this process opens, lists, connects to or changes.
_EVENTS = frozenset({"open", "os.listdir", "os.scandir", "sqlite3.connect", "os.remove",
                     "os.rename", "os.mkdir", "os.rmdir", "os.chmod", "os.chown", "os.utime",
                     "os.truncate", "os.link", "os.symlink", "shutil.copyfile", "shutil.move"})
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC
_RECORDING: list | None = None
_HOOKED: list = []


def _hook(event: str, args: tuple) -> None:
    seen = _RECORDING
    if seen is None or event not in _EVENTS or not args:
        return
    path = args[0]
    if not isinstance(path, (str, bytes, os.PathLike)):
        return  # an open descriptor (os.fdopen): its path was recorded when it was opened
    writes = event != "open" and event not in ("os.listdir", "os.scandir", "sqlite3.connect")
    if event == "open":
        mode = args[1] if len(args) > 1 else None
        flags = args[2] if len(args) > 2 else None
        writes = (isinstance(mode, str) and any(c in mode for c in "wax+")) or (
            isinstance(flags, int) and bool(flags & _WRITE_FLAGS))
    seen.append((event, os.path.realpath(os.fsdecode(path)), writes))


@contextmanager
def opened_paths():
    """Records ``(event, real path, writes)`` for every path the process opens, lists, connects
    to or changes while the block runs (``sys.addaudithook``; the hook stays installed and does
    nothing outside such a block)."""
    global _RECORDING
    if not _HOOKED:
        sys.addaudithook(_hook)
        _HOOKED.append(True)
    seen: list = []
    _RECORDING = seen
    try:
        yield seen
    finally:
        _RECORDING = None


def inside(events: list, folder: Path) -> list:
    """The recorded events whose path lies in ``folder`` (or is it)."""
    root = os.path.realpath(folder)
    return [e for e in events if e[1] == root or e[1].startswith(root + os.sep)]
