"""OPERATOR-AUTHORED INSTRUCTION LINES: the one writer and the chain reader (paper mode,
``[paper] instructions = "operator"``; the owner's DECIDED 89 and 91; the design note
``orchestration/paper3/DESIGN_operator_authored_instructions.md``, section b).

THE FILE is the session's replay file (``[source] file``: the owner's own regular file, mode
0600). Every line must be written by ``append_line`` (``scripts/paper_operator_line.py``), in ONE
write; the reader cannot tell who wrote a line (WHAT THE CHAIN PROVES, below):

    {"operator_line":1,"file":"<32 hex>","seq":<n>,"prev":"<64 hex>","post":{<SourcePost>}}

* ``post``: the instruction, a ``SourcePost`` with provenance ``OPERATOR_AUTHORED``, author
  ``OPERATOR_AUTHOR_ID``, revision 1, its text complete, and ``published_at`` and ``received_at``
  both the moment the writer wrote it, in UTC, from the machine clock. No time is ever passed in:
  the writer has no time argument.
* ``file``: the file's own id, drawn at random by the writer for the file's first line and repeated
  on every later line. A new file has a new id.
* ``seq``: the line's number in the file, from 1.
* ``prev``: the SHA-256 of the line before it (its exact bytes without the newline); for line 1,
  64 zeros. The file is a hash chain.

THE WRITER (``append_line``) takes the instruction text only. It holds an exclusive lock on the
file while it reads it and appends (two writers at once are serialised: each chains to the line
the other wrote), refuses a file whose chain is broken or whose last line is incomplete, refuses
while the machine clock reads earlier than the last line's stamp (the clock stepped back), and
appends exactly one line with one ``O_APPEND`` write, then syncs it. ``start_new_file`` keeps the
current file as evidence (renamed ``<name>.<UTC time>.kept``, untouched) and starts an empty one.

THE READER (``OperatorLineSource``, the session's source) reads the whole file at every poll:

* only complete lines (ended by a newline): a last line still being written is waited for, never
  judged and never acted on;
* the chain is verified from line 1 at every poll, and the line before the cursor must still be
  the line read there (its SHA-256 is persisted with the cursor at each commit, so a line edited,
  removed or replaced while the service was stopped is found after a restart);
* at the first break (a line edited, inserted, reordered or removed; a line not written by the
  writer; another file's line) that line and every later line of the file are refused
  (``CHAIN_BROKEN``), journaled and alerted, until a new file: the break is persisted, so a file
  repaired by hand stays refused;
* a line stamped earlier than the line before it is refused (``STAMP_BEFORE_PREVIOUS``); the chain
  holds, so the lines after it are read as usual;
* a NEW FILE is another inode at the path (``--new-file`` renames the old file aside and creates
  a new one) whose first line differs from the first line read so far (another file id of the
  writer's, or another first line): it is read from its line 1, the switch journaled
  (``NEW_FILE``) with the old file's id, inode, last line read and its break, if any. While the
  new file is still empty nothing is read and nothing is broken (round 5, (c1)). The SAME inode
  is the same file: any change in it is the chain's, a truncation included (``CHAIN_BROKEN``,
  "lines were removed"); another inode with the same first line (a kept file copied back) is the
  same file again.

WHAT THE CHAIN PROVES, and what it does not. It proves the order and integrity of lines once their
hash is fixed: a line edited, inserted, reordered or removed after a later line was written over
it, or after the service's cursor passed it, breaks the chain. It does NOT prove who wrote a line.
Anything running as the owner's user (the file is his, 0600) can append a line in the writer's
format with any stamp it chooses, or rewrite every line the service has not yet read; such a line
passes the chain and the lock and is acted on as the owner's. So, for the whole session, nothing
but the owner's writer may write the file (docs/RUNTIME.md, the runbook's preconditions).

The per-line rules of the line itself (its provenance, its author, its two times, its revision)
are paper mode's lock (``runtime.paper.line_problem``); the chain's verdict on each line is handed
to the lock (``verdict``). Nothing here decides or sends anything.
"""
from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError

from tradingbot.runtime.sources import PrivateFileError, ReplayFileSource, SourceError
from tradingbot.source_events import OPERATOR_AUTHOR_ID, Provenance, SourcePost

FORMAT = 1
KEYS = frozenset({"operator_line", "file", "seq", "prev", "post"})
GENESIS = "0" * 64  # the ``prev`` of a file's first line
LOCK_WAIT_SECONDS = 5.0  # a second writer waits this long for the first, then gives up
CHAIN_BROKEN = "PAPER_OPERATOR_CHAIN_BROKEN"
NEW_FILE = "PAPER_OPERATOR_NEW_FILE"
STAMP_BEFORE_PREVIOUS = "PAPER_OPERATOR_LINE_BEFORE_PREVIOUS"
KEPT_SUFFIX = ".kept"
_FILE_ID = re.compile(r"^[0-9a-f]{32}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class WriteRefused(Exception):
    """The writer refused: nothing was written."""


def line_sha256(line: bytes) -> str:
    """The chain's hash of one line: its exact bytes, without the newline."""
    return hashlib.sha256(line).hexdigest()


def complete_lines(raw: bytes) -> list[bytes]:
    """The file's complete lines, each ended by a newline (returned without it). Bytes after the
    last newline are a line still being written: left out, never judged."""
    end = raw.rfind(b"\n")
    return raw[:end].split(b"\n") if end >= 0 else []


@dataclass(frozen=True)
class Line:
    number: int  # from 1
    raw: bytes
    sha256: str
    envelope: dict | None  # the writer's fields, when the line is the writer's shape
    post: SourcePost | None  # the instruction, when one can be read from the line
    defect: str | None  # why the line is not a well-formed line of the writer, or None


def _bare_post(obj: dict) -> SourcePost | None:
    """A post record written by other means (a plain ``SourcePost`` line): read only so that its
    refusal can name it by its identifiers."""
    if not ("schema_version" in obj or ("source_id" in obj and "post_id" in obj)):
        return None
    try:
        return SourcePost.model_validate(obj)
    except (ValidationError, ValueError, TypeError):
        return None


def read_line(number: int, raw: bytes) -> Line:
    """One complete line as the writer's format reads it."""
    sha = line_sha256(raw)

    def bad(why: str, post: SourcePost | None = None, envelope: dict | None = None) -> Line:
        return Line(number, raw, sha, envelope, post, why)

    try:
        obj = json.loads(raw)
    except (ValueError, RecursionError, MemoryError):  # a hostile line: a named break, never a crash
        return bad("is not JSON")
    if not isinstance(obj, dict):
        return bad("is not a JSON object")
    if set(obj) != KEYS:
        return bad("is not a line of the writer (no file, sequence or chain)", _bare_post(obj))
    try:
        post = SourcePost.model_validate(obj["post"])
    except (ValidationError, ValueError, TypeError):
        post = None
    if obj["operator_line"] != FORMAT:
        return bad(f"has format {obj['operator_line']!r}, not {FORMAT}", post)
    if not (isinstance(obj["file"], str) and _FILE_ID.match(obj["file"])):
        return bad("carries no file id", post)
    if type(obj["seq"]) is not int or obj["seq"] < 1:
        return bad("carries no sequence number", post)
    if not (isinstance(obj["prev"], str) and _SHA256.match(obj["prev"])):
        return bad("carries no chain hash", post)
    if post is None:
        return bad("carries no valid post", envelope=obj)
    return Line(number, raw, sha, obj, post, None)


def chain_break(lines: list[Line]) -> tuple[int, str] | None:
    """The first line (numbered from 1) at which the chain breaks, and why; None when it holds."""
    prev, file_id = GENESIS, None
    for ln in lines:
        n = ln.number
        if ln.defect:
            return n, f"line {n} {ln.defect}"
        env = ln.envelope
        if file_id is None:
            file_id = env["file"]
        elif env["file"] != file_id:
            return n, f"line {n} belongs to another file ({env['file']}, not {file_id})"
        if env["seq"] != n:
            return n, (f"line {n} carries sequence {env['seq']}: a line was inserted, removed or "
                       "reordered")
        if env["prev"] != prev:
            return n, (f"line {n} does not chain to the line before it: a line was edited, "
                       "inserted, removed or reordered")
        prev = ln.sha256
    return None


def read_lines(raw: bytes) -> list[Line]:
    return [read_line(i + 1, r) for i, r in enumerate(complete_lines(raw))]


# ============================================================================= the one writer


def _open_private(path: Path) -> int:
    """A descriptor of the operator file for appending, after the replay file's own checks: the
    user's own regular file, no symlink, no group or other permission bit (0600)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise WriteRefused(f"{path} does not exist: start the session's file first "
                           "(scripts/paper_operator_line.py --new-file)") from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise WriteRefused(f"{path} must be a regular file, not a symlink")
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise WriteRefused(f"{path} must be the user's own file, mode 0600 (it has mode "
                               f"{stat.S_IMODE(st.st_mode):o})")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _lock(fd: int, path: Path) -> None:
    """The writer's exclusive lock on the file (released when the descriptor closes); after it,
    the path must still be this file (a new file started meanwhile: write again)."""
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError as exc:
            if exc.errno not in (errno.EWOULDBLOCK, errno.EAGAIN):
                raise
            if time.monotonic() >= deadline:
                raise WriteRefused(f"another writer has held {path} for {LOCK_WAIT_SECONDS:.0f} "
                                   "s: nothing written; write the line again") from None
            time.sleep(0.02)
    held = os.fstat(fd)
    try:
        now = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        now = None
    if now is None or (held.st_dev, held.st_ino) != (now.st_dev, now.st_ino):
        raise WriteRefused(f"{path} was replaced (a new file started) while this line waited: "
                           "nothing written; write the line again")


def _read_all(fd: int) -> bytes:
    size, chunks, offset = os.fstat(fd).st_size, [], 0
    while offset < size:
        chunk = os.pread(fd, size - offset, offset)
        if not chunk:
            break
        chunks.append(chunk)
        offset += len(chunk)
    return b"".join(chunks)


def append_line(path: str | Path, text: str) -> dict:
    """THE ONE WRITER: append ``text`` as the next instruction of the operator file at ``path``,
    stamped NOW from the machine clock (``published_at`` and ``received_at``, UTC), chained to the
    line before it. One ``O_APPEND`` write, then ``fsync``. Takes no time. Returns what was
    written: the file id, the sequence number, the stamp, the line's SHA-256 and its source id.
    ``WriteRefused`` when nothing was written."""
    if not isinstance(text, str) or not text.strip():
        raise WriteRefused("an empty instruction: nothing written")
    p = Path(path)
    fd = _open_private(p)
    try:
        _lock(fd, p)
        raw = _read_all(fd)
        if raw and not raw.endswith(b"\n"):
            raise WriteRefused(f"the last line of {p} is incomplete (a write that did not finish): "
                               "nothing written; start a new file (--new-file)")
        lines = read_lines(raw)
        broken = chain_break(lines)
        if broken:
            raise WriteRefused(f"{CHAIN_BROKEN}: {broken[1]}: nothing written; the service refuses "
                               "every line of this file from there. Start a new file (--new-file): "
                               "the old one is kept as evidence")
        now = datetime.now(UTC)
        if lines:
            last = lines[-1]
            if now < last.post.published_at:
                behind = (last.post.published_at - now).total_seconds()
                raise WriteRefused(f"the machine clock reads {behind:.3f} s earlier than the stamp "
                                   f"of line {last.number} (the clock stepped back): nothing "
                                   "written; check the clock's network time and write the line "
                                   "again once it has passed that stamp")
            file_id, seq, prev = last.envelope["file"], last.number + 1, last.sha256
        else:
            file_id, seq, prev = secrets.token_hex(16), 1, GENESIS
        sid = f"op-{file_id}-{seq}"
        post = SourcePost(source_id=sid, post_id=sid, revision=1, author_id=OPERATOR_AUTHOR_ID,
                          verified_author=True, text=text, text_complete=True, is_repost=False,
                          published_at=now, received_at=now,
                          provenance=Provenance.OPERATOR_AUTHORED)
        body = json.dumps({"operator_line": FORMAT, "file": file_id, "seq": seq, "prev": prev,
                           "post": post.model_dump(mode="json")},
                          ensure_ascii=True, separators=(",", ":")).encode("ascii")
        written = os.write(fd, body + b"\n")  # ONE write; O_APPEND puts it at the end
        if written != len(body) + 1:
            raise OSError(errno.EIO, f"short write to {p}: {written} of {len(body) + 1} bytes "
                                     "(the last line is incomplete; start a new file)")
        os.fsync(fd)
    finally:
        os.close(fd)  # releases the lock
    return {"file": file_id, "seq": seq, "published_at": now.isoformat(),
            "sha256": line_sha256(body), "source_id": sid, "path": str(p)}


def unread_lines(path: str | Path, runtime_db: str | Path) -> int:
    """How many complete lines of the file at ``path`` the session's runtime store does NOT show
    as read (``--new-file`` refuses while there are any: round 5, (d)). The store is read
    read-only (never created); none at all: 0 (no session has read anything; before the
    session). Same file as the store's (its id, or its first line): the lines past the store's
    cursor, or 0 when the store shows the file broken (they would never act). Another file: all
    of them."""
    p, db = Path(path), Path(runtime_db)
    if not p.exists() or not db.exists():
        return 0
    lines = read_lines(p.read_bytes())
    if not lines:
        return 0
    con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        row = con.execute("SELECT value FROM source_state WHERE name='replay'").fetchone()
    except sqlite3.Error:
        row = None
    finally:
        con.close()
    state = json.loads(row[0]) if row else {}
    op = state.get("operator") or {}
    first = lines[0]
    same = (first.envelope is not None and first.envelope["file"] == op.get("file")) \
        or first.sha256 == op.get("first")
    if same and op.get("broken"):
        return 0
    return max(0, len(lines) - (int(state.get("next_line", 0)) if same else 0))


def start_new_file(path: str | Path) -> Path | None:
    """A NEW FILE for the session (after a chain break, or to start): the current file, if any,
    is kept as evidence, untouched, renamed ``<name>.<UTC time>.kept`` beside it (under the
    writer's lock, so no line is appended to it meanwhile); an empty private file (0600) is
    created at ``path``. Returns the kept file's path (None when there was none). The service
    reads the new file from its first line once the writer has written it (a new file id)."""
    p = Path(path)
    kept = None
    if os.path.lexists(p):
        fd = _open_private(p)
        try:
            _lock(fd, p)
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
            kept = p.with_name(f"{p.name}.{stamp}{KEPT_SUFFIX}")
            if os.path.lexists(kept):
                raise WriteRefused(f"{kept} exists: nothing changed; try again")
            os.rename(p, kept)
        finally:
            os.close(fd)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.fsync(fd)
    finally:
        os.close(fd)
    return kept


# ============================================================================= the reader


class OperatorLineSource(ReplayFileSource):
    """The source of an operator session: the private replay file read as the writer's chain (see
    the module doc). The cursor is the number of lines consumed, as for any replay file; with it
    the source state keeps the file's id, the SHA-256 of its first line and its inode (device
    and inode number; from the poll that first reads the file), the consumed line's SHA-256
    (``head``) and number (at each commit), and the break once one is found (persisted at
    once)."""

    def __init__(self, path: str | Path, store, *, clock=None, name: str = "replay"):
        super().__init__(path, store, clock=clock, name=name, private=True)
        self._verdicts: dict[int, str | None] = {}
        self.notices: list[tuple[str, dict]] = []

    def verdict(self, post: SourcePost) -> str | None:
        """The chain's verdict on a line this poll returned (None: it may be judged by the lock)."""
        return self._verdicts.get(id(post))

    def take_notices(self) -> list[tuple[str, dict]]:
        """What the reader found that is not one line's refusal (a chain break, a new file), for
        the service to journal and alert; each is handed out once."""
        out, self.notices = self.notices, []
        return out

    def _raw(self) -> tuple[bytes, list[int]]:
        """The file's bytes and its identity (device and inode), both from ONE descriptor opened
        after the replay file's own checks (``sources.read_private_file``'s: no symlink, a regular
        file, the user's own, mode 0600)."""
        try:
            st = os.lstat(self.path)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                raise PrivateFileError(f"{self.path} must be a regular file, not a symlink")
            fd = os.open(self.path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, "rb") as fh:
                st = os.fstat(fh.fileno())
                if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() \
                        or st.st_mode & 0o077:
                    raise PrivateFileError(f"{self.path} must be the user's own regular file, "
                                           f"mode 0600 (it has mode {stat.S_IMODE(st.st_mode):o})")
                return fh.read(), [st.st_dev, st.st_ino]
        except PrivateFileError as exc:
            raise SourceError(f"replay file refused: {exc}") from None
        except OSError as exc:
            raise SourceError(f"replay file unreadable: {type(exc).__name__}") from None

    @staticmethod
    def _other_file(first: Line, op: dict, same_inode: bool) -> bool:
        """Is the file at the path not the file read so far (a new file, from its first line)?
        The same inode is the same file: any change in it, a truncation included, is the chain's.
        Another inode is another file when its first line differs from the first line read so
        far (another file id of the writer's, or another first line); with the same first line
        (a kept file copied back, a tool that rewrote the file) it is the same file again."""
        if op.get("file") is None and op.get("first") is None:
            return True  # nothing read yet: this file is adopted (no notice)
        if same_inode:
            return False
        if first.envelope is not None:
            return first.envelope["file"] != op.get("file")
        return first.sha256 != op.get("first")

    def poll(self) -> list[SourcePost]:
        state = self._state()
        op = dict(state.get("operator") or {})
        raw, inode = self._raw()
        lines = read_lines(raw)
        now = self.clock()
        same_inode = op.get("inode") == inode
        if not lines and op.get("inode") is not None and not same_inode:
            # another inode, still empty: a new file (``--new-file``) not yet written. Nothing to
            # read and nothing broken; the old file's state stays until the new file's first line
            # (a kept file put back is then simply the same file again)
            self._pending.reset([])
            self._verdicts = {}
            return []
        if lines and self._other_file(lines[0], op, same_inode):
            if op.get("file") is not None or op.get("first") is not None \
                    or int(state.get("next_line", 0)):
                self.notices.append((NEW_FILE, {
                    "file": lines[0].envelope["file"] if lines[0].envelope else None,
                    "first": lines[0].sha256, "inode": inode, "old_file": op.get("file"),
                    "old_first": op.get("first"), "old_inode": op.get("inode"),
                    "old_head": op.get("head"), "old_lines_read": int(state.get("next_line", 0)),
                    "old_broken": op.get("broken")}))
            op = {"file": lines[0].envelope["file"] if lines[0].envelope else None,
                  "first": lines[0].sha256, "inode": inode, "head": None, "seq": 0,
                  "broken": None}
            state = {"next_line": 0, "operator": op}
            self.store.put_source_state(self.name, state, now)
        elif lines and not same_inode:
            # the same file under another inode (or a state from before inodes were kept): its
            # inode from now on, so that a truncation of it is a truncation of the same file
            op = {**op, "inode": inode}
            state = {**state, "operator": op}
            self.store.put_source_state(self.name, state, now)
        start = int(state.get("next_line", 0))
        broken = chain_break(lines)
        if start and (broken is None or broken[0] > start):
            # the lines already read must be the lines that were read (a restart included)
            if len(lines) < start:
                broken = (len(lines) + 1, (f"the file has {len(lines)} complete line(s), fewer "
                                           f"than the {start} already read: lines were removed"))
            elif lines[start - 1].sha256 != op.get("head"):
                broken = (start, f"line {start}, already read, was changed after it was read")
        if broken and not op.get("broken"):
            op = {**op, "broken": {"line": broken[0], "reason": broken[1]}}
            state = {**state, "operator": op}
            self.store.put_source_state(self.name, state, now)
            self.notices.append((CHAIN_BROKEN, {"file": op.get("file"), "first": op.get("first"),
                                                "line": broken[0], "reason": broken[1],
                                                "lines": len(lines), "lines_read": start}))
        stop = op.get("broken")
        released, self._verdicts = [], {}
        for ln in lines[start:]:
            if ln.post is None:
                continue  # nothing to refuse by identity: the chain break names the line
            problem = None
            if stop and ln.number >= stop["line"]:
                problem = (f"{CHAIN_BROKEN}: {stop['reason']}; every line from line "
                           f"{stop['line']} of this file is refused until a new file")
            elif ln.number > 1 and lines[ln.number - 2].post is not None \
                    and ln.post.published_at < lines[ln.number - 2].post.published_at:
                problem = (f"{STAMP_BEFORE_PREVIOUS}: line {ln.number} is stamped "
                           f"{ln.post.published_at.isoformat()}, before line {ln.number - 1} "
                           f"({lines[ln.number - 2].post.published_at.isoformat()}): the clock "
                           "stepped back between them")
            self._verdicts[id(ln.post)] = problem
            released.append((ln.post, {"next_line": ln.number, "head": ln.sha256}))
        self._pending.reset(released)
        return [p for p, _ in released]

    def commit(self, post: SourcePost) -> None:
        update = self._pending.pop(post)
        state = self._state()
        op = {**(state.get("operator") or {}), "head": update["head"], "seq": update["next_line"]}
        self.store.put_source_state(self.name, {**state, "next_line": update["next_line"],
                                                "operator": op}, self.clock())


__all__ = ["CHAIN_BROKEN", "FORMAT", "GENESIS", "KEPT_SUFFIX", "KEYS", "LOCK_WAIT_SECONDS",
           "NEW_FILE", "STAMP_BEFORE_PREVIOUS", "Line", "OperatorLineSource", "WriteRefused",
           "append_line", "chain_break", "complete_lines", "line_sha256", "read_line",
           "read_lines", "start_new_file", "unread_lines"]
