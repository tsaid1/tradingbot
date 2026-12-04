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

Two OPTIONAL RECORDS share the chain (the same four fields, ``post`` replaced by the record's
body). They are never instructions: the reader hands nothing of them to the service, which acts
on nothing in them. A file without them reads exactly as before.

* ``new_file`` (a file's FIRST line only): written by the writer's new-file start; what it knew of
  the file it replaced: ``{"at": <UTC>, "old_file": <its id or null>, "old_last_line": <its
  number of complete lines>, "unread": [<the numbers of its instructions the service had not
  read>] or "unknown" (no runtime store to say)}``.
* ``acknowledged``: the owner's acknowledgment of those unread lines, ``{"at": <UTC>, "unread":
  <the first record's list, repeated>}``; at most one, only after a first record that names
  unread lines.

THE WRITER (``append_line``) takes the instruction text only. It holds an exclusive lock on the
file while it reads it and appends (two writers at once are serialised: each chains to the line
the other wrote), refuses a file whose chain is broken or whose last line is incomplete, refuses
while the machine clock reads earlier than the last line's stamp (the clock stepped back), and
appends exactly one line with one ``O_APPEND`` write, then syncs it. ``start_new_file`` keeps the
current file as evidence (renamed ``<name>.<UTC time>.kept``, untouched) and starts an empty one.
The owner's writer (``write_instruction``) adds its own guards to the append: a text identical
to an earlier instruction of the same file is refused unless the owner says it is meant, and a
file that is not shown to be the writer's own (empty, or its first line not the writer's) is
refused before anything else (``own_file_problem``; the S&P 500 collector's delivery file, for
one, is never appended to). The owner's new file (``start_operator_file``) refuses such a file
too unless forced, counts, under the lock, the lines of the current file the session's runtime
store does not show as read, refuses while there are any unless forced, and starts the new file
with its first record (what it knew: those lines' numbers, or "unknown" with no store);
``acknowledge_unread`` writes the owner's acknowledgment of them.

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
  same file again;
* LINES NEVER READ: a file whose first record names unread lines of the file it replaced (or says
  their reading is unknown), with no acknowledgment before any break, is announced
  (``LINES_NEVER_READ``, their numbers, never their text) every time the reader opens it: at the
  first poll of every start of the service, and at the switch to it; the acknowledgment is
  journaled once (``UNREAD_ACKNOWLEDGED``). While they stay unacknowledged, the reader names
  them after every poll (``lines_never_read``), so that the service keeps their alert open.

* A REPEATED TEXT is labelled: an instruction released whose text is identical to an earlier
  instruction of the same file (``repeated``, the writer's own comparison), however it was
  written (``--again``, the bare append), is noticed once (``REPEATED_INSTRUCTION``: the file id,
  its line and ``repeat_of``, the LATEST earlier line with that text; never the text), for the
  service to journal. ``repeat_of`` says "the same text as line N", no more: line N may never
  have acted (the lock may have refused it). Nothing else: it is released and acted on exactly as any line (a repeat
  the owner means is his trading choice). Once per line: the last line so noticed is kept with
  the file's state, so a restart that releases it again does not notice it again.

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
LINES_NEVER_READ = "PAPER_OPERATOR_LINES_NEVER_READ"
UNREAD_ACKNOWLEDGED = "PAPER_OPERATOR_UNREAD_ACKNOWLEDGED"
REPEATED_INSTRUCTION = "PAPER_OPERATOR_REPEATED_INSTRUCTION"
# the two optional records: the record's key and its body's keys
RECORDS = {"new_file": frozenset({"at", "old_file", "old_last_line", "unread"}),
           "acknowledged": frozenset({"at", "unread"})}
UNKNOWN = "unknown"  # a first record's "unread" when no runtime store could say what was read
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
    record: str | None = None  # "new_file" or "acknowledged": one of the two optional records
    at: datetime | None = None  # a record's time (an instruction's is its post's published_at)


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
    kind = _record_kind(obj)
    if set(obj) != KEYS and kind is None:
        return bad("is not a line of the writer (no file, sequence or chain)", _bare_post(obj))
    post = None
    if kind is None:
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
    if kind is not None:
        at = _record_problem(kind, obj[kind])
        if isinstance(at, str):
            return bad(f"carries a malformed {kind} record ({at})", envelope=obj)
        return Line(number, raw, sha, obj, None, None, record=kind, at=at)
    if post is None:
        return bad("carries no valid post", envelope=obj)
    return Line(number, raw, sha, obj, post, None)


def _record_kind(obj: dict) -> str | None:
    """The optional record a line of the writer's shape is ("new_file" or "acknowledged"): the
    four envelope fields and exactly one record key in place of ``post``; None otherwise."""
    base = KEYS - {"post"}
    extra = set(obj) - base
    if not base <= set(obj) or len(extra) != 1:
        return None
    (key,) = extra
    return key if key in RECORDS else None


def _utc(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    return at if at.utcoffset() is not None and at.utcoffset().total_seconds() == 0 else None


def _unread_ok(unread, last_line: int | None = None) -> bool:
    """A record's "unread": "unknown", or line numbers from 1, ascending, without repeats (and
    within the old file's lines when its number is known)."""
    if unread == UNKNOWN:
        return True
    if not isinstance(unread, list) or not all(type(n) is int and n >= 1 for n in unread):
        return False
    if unread != sorted(set(unread)):
        return False
    return last_line is None or all(n <= last_line for n in unread)


def _record_problem(kind: str, body) -> datetime | str:
    """A record body's time when it is well formed, else why it is not."""
    if not isinstance(body, dict) or set(body) != RECORDS[kind]:
        return f"its fields are not {sorted(RECORDS[kind])}"
    at = _utc(body["at"])
    if at is None:
        return "its time is not a UTC time"
    if kind == "new_file":
        old = body["old_file"]
        if old is not None and not (isinstance(old, str) and _FILE_ID.match(old)):
            return "its old file id is not a file id"
        if type(body["old_last_line"]) is not int or body["old_last_line"] < 0:
            return "its old file's last line is not a line number"
        if not _unread_ok(body["unread"], body["old_last_line"]):
            return "its unread lines are not line numbers of the old file, or \"unknown\""
    elif not _unread_ok(body["unread"]) or not body["unread"]:
        return "it acknowledges no unread line"
    return at


def chain_break(lines: list[Line]) -> tuple[int, str] | None:
    """The first line (numbered from 1) at which the chain breaks, and why; None when it holds."""
    prev, file_id, acknowledged = GENESIS, None, False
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
        if ln.record == "new_file" and n != 1:
            return n, f"line {n} is a new-file record, which only a file's first line can be"
        if ln.record == "acknowledged":
            first = lines[0].envelope.get("new_file") if lines[0].record == "new_file" else None
            if first is None or not first["unread"] or acknowledged \
                    or env["acknowledged"]["unread"] != first["unread"]:
                return n, (f"line {n} acknowledges unread lines that the file's first record "
                           "does not name, or that were acknowledged already")
            acknowledged = True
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
    """THE ONE WRITER's append: ``text`` as the next instruction of the operator file at ``path``,
    stamped NOW from the machine clock (``published_at`` and ``received_at``, UTC), chained to the
    line before it. One ``O_APPEND`` write, then ``fsync``. Takes no time. Returns what was
    written: the file id, the sequence number, the stamp, the line's SHA-256 and its source id.
    ``WriteRefused`` when nothing was written. This is the chain's bare append; the owner's
    writer (``scripts/paper_operator_line.py``) goes through ``write_instruction``, which adds
    the writer's own guards (a repeated instruction)."""
    return _append(path, text)


def repeated(lines: list[Line], text: str) -> list[Line]:
    """The earlier instructions of the file whose text, as the chain records it (the post's
    ``text``), is exactly ``text``; the latest last."""
    return [ln for ln in lines if ln.post is not None and ln.post.text == text]


def write_instruction(path: str | Path, text: str, *, again: bool = False) -> dict:
    """THE OWNER'S WRITE (``scripts/paper_operator_line.py``): ``append_line`` with the writer's
    guards, checked under the writer's lock with the file as it is at that moment:

    * A REPEATED INSTRUCTION: a text identical to an earlier instruction of the same file is
      refused (nothing written), naming that line's number and stamp, unless ``again`` (the owner
      says it is meant). An instruction written twice is acted on twice wherever the session's
      rules allow it (a reduction reduces again; an opening written again after its idea closed
      opens a new idea): the slip a recalled shell command makes (round 5, (e4)). The reader and
      the runtime do not look at this: they act on every admitted line, as before.
    * A LINE END in the text (any character Python's ``str.splitlines`` breaks a line at) is
      refused (nothing written): two lines piped in at once would otherwise become ONE
      instruction, which the interpreter reads as one post (the runtime reviewer's reply 10).
      One instruction per write.
      (The script removes the one final line end of piped input before this.)"""
    if isinstance(text, str) and text.strip() and text.splitlines() != [text]:
        raise WriteRefused("the instruction holds a line end (more than one line): nothing "
                           "written. Write one instruction per write, on one line; two lines "
                           "piped in at once are two instructions: write each by itself")

    def guard(lines: list[Line]) -> None:
        same = [] if again else repeated(lines, text)
        if same:
            last = same[-1]
            more = (f" (and {len(same) - 1} earlier line(s) with the same text)"
                    if len(same) > 1 else "")
            raise WriteRefused(
                f"the same instruction as line {last.number}, written at "
                f"{last.post.published_at.isoformat()}{more}: nothing written. An instruction "
                "written twice is acted on twice (a reduction reduces again; an opening written "
                "again after its idea closed opens a new one). If you mean it again, write it "
                "with --again")
    return _append(path, text, guard, own=True)


def _append(path: str | Path, text: str, guard=None, *, own: bool = False) -> dict:
    if not isinstance(text, str) or not text.strip():
        raise WriteRefused("an empty instruction: nothing written")

    def instruction(file_id: str, seq: int, now: datetime) -> tuple[str, dict, dict]:
        sid = f"op-{file_id}-{seq}"
        post = SourcePost(source_id=sid, post_id=sid, revision=1, author_id=OPERATOR_AUTHOR_ID,
                          verified_author=True, text=text, text_complete=True, is_repost=False,
                          published_at=now, received_at=now,
                          provenance=Provenance.OPERATOR_AUTHORED)
        return "post", post.model_dump(mode="json"), {"published_at": now.isoformat(),
                                                      "source_id": sid}

    return _write(path, instruction, guard, own=own)


NOT_OWN_ADVICE = ("Check the config's [source] file: it must be your own operator file, in a "
                  "folder of its own, never another program's file (such as the S&P 500 "
                  "collector's delivery file). If this file really is the session's operator "
                  "file, start it anew with --new-file --force: the file found there is kept "
                  "aside, untouched")


def own_file_problem(raw: bytes) -> str | None:
    """Why the file holding ``raw`` is not shown to be the writer's own chain (None: it is): an
    empty file (every file the writer starts holds its first record, so an empty one was made by
    something else: an older writer, or another program), or a first line that is not a complete,
    well-formed line of the writer. Only the first line is judged here; a break later in the file
    is the chain's (the writer's own file, broken)."""
    if not raw:
        return ("is empty and was not started by this writer (every file the writer starts holds "
                "its first record)")
    lines = read_lines(raw)
    if not lines:
        return "holds no complete line: it is not shown to be this writer's file"
    if lines[0].envelope is None or lines[0].defect is not None:
        return "is not this writer's operator file: its first line is not a line the writer wrote"
    return None


def _write(path: str | Path, make, guard=None, *, own: bool = False) -> dict:
    """The one way a line enters a file: under the writer's lock, the file read whole; refused
    (nothing written) when its last line is incomplete, its chain broken, ``guard`` refuses, or
    the clock reads earlier than the last line's time; then ``make(file_id, seq, now)`` gives the
    line's key, its value and what to report, and the line is chained, written in ONE
    ``O_APPEND`` write and synced. ``own``: the file must first be the writer's own
    (``own_file_problem``), before any other check."""
    p = Path(path)
    fd = _open_private(p)
    try:
        _lock(fd, p)
        raw = _read_all(fd)
        problem = own_file_problem(raw) if own else None
        if problem:
            raise WriteRefused(f"{p} {problem}: nothing written. {NOT_OWN_ADVICE}")
        if raw and not raw.endswith(b"\n"):
            raise WriteRefused(f"the last line of {p} is incomplete (a write that did not finish): "
                               "nothing written; start a new file (--new-file)")
        lines = read_lines(raw)
        broken = chain_break(lines)
        if broken:
            raise WriteRefused(f"{CHAIN_BROKEN}: {broken[1]}: nothing written; the service refuses "
                               "every line of this file from there. Start a new file (--new-file): "
                               "the old one is kept as evidence")
        if guard is not None:
            guard(lines)
        now = datetime.now(UTC)
        if lines:
            last = lines[-1]
            last_at = last.post.published_at if last.post is not None else last.at  # a record's
            if now < last_at:
                behind = (last_at - now).total_seconds()
                raise WriteRefused(f"the machine clock reads {behind:.3f} s earlier than the stamp "
                                   f"of line {last.number} (the clock stepped back): nothing "
                                   "written; check the clock's network time and write the line "
                                   "again once it has passed that stamp")
            file_id, seq, prev = last.envelope["file"], last.number + 1, last.sha256
        else:
            file_id, seq, prev = secrets.token_hex(16), 1, GENESIS
        key, value, report = make(file_id, seq, now)
        body = json.dumps({"operator_line": FORMAT, "file": file_id, "seq": seq, "prev": prev,
                           key: value},
                          ensure_ascii=True, separators=(",", ":")).encode("ascii")
        written = os.write(fd, body + b"\n")  # ONE write; O_APPEND puts it at the end
        if written != len(body) + 1:
            raise OSError(errno.EIO, f"short write to {p}: {written} of {len(body) + 1} bytes "
                                     "(the last line is incomplete; start a new file)")
        os.fsync(fd)
    finally:
        os.close(fd)  # releases the lock
    return {"file": file_id, "seq": seq, **report, "sha256": line_sha256(body), "path": str(p)}


def acknowledge_unread(path: str | Path) -> dict:
    """THE OWNER'S ACKNOWLEDGMENT (``--acknowledge-unread``) of the lines the file's first record
    names as never read (or whose reading it says is unknown): one ``acknowledged`` record,
    chained like any line, repeating that list. Refused (nothing written) when the first record
    names none, or they were acknowledged already. From then on the service no longer announces
    them."""
    def guard(lines: list[Line]) -> None:
        first = lines[0].envelope.get("new_file") if lines and lines[0].record == "new_file" \
            else None
        if first is None or not first["unread"]:
            raise WriteRefused("nothing to acknowledge: this file's first record names no line of "
                               "the old file as never read: nothing written")
        if any(ln.record == "acknowledged" for ln in lines):
            raise WriteRefused("nothing to acknowledge: the unread lines of the old file were "
                               "acknowledged already in this file: nothing written")
        unread.append(first["unread"])

    unread: list = []

    def record(file_id: str, seq: int, now: datetime) -> tuple[str, dict, dict]:
        return "acknowledged", {"at": now.isoformat(), "unread": unread[0]}, {
            "at": now.isoformat(), "acknowledged": unread[0]}

    return _write(path, record, guard, own=True)


def valid_acknowledgment(lines: list[Line], broken_line: int | None) -> Line | None:
    """THE acknowledgment that counts, one judgment for the reader and the writer: the file's
    acknowledgment record, if one stands before any break (``broken_line``: the line the file is
    broken at, or None). An acknowledgment after a break does not count."""
    return next((ln for ln in lines if ln.record == "acknowledged"
                 and (broken_line is None or ln.number < broken_line)), None)


def unacknowledged_record(lines: list[Line], runtime_db: str | Path) -> tuple | None:
    """The current file's first record's unread lines (numbers, or "unknown") when it names any
    and no acknowledgment counts (``valid_acknowledgment``), with the line the file is broken at
    (None: unbroken); None otherwise. The break is the earlier of the file's own chain break and
    the break the session's store records for this same file (the reader's persisted break), so
    the writer judges with the reader's own rule. Read only."""
    if not lines or lines[0].record != "new_file" or not lines[0].envelope["new_file"]["unread"]:
        return None
    breaks = []
    own = chain_break(lines)
    if own:
        breaks.append(own[0])
    op = (_store_state(runtime_db) or {}).get("operator") or {}
    first = lines[0]
    if op.get("broken") and (op.get("file") == first.envelope["file"]
                             or op.get("first") == first.sha256):
        breaks.append(op["broken"]["line"])
    broken_line = min(breaks) if breaks else None
    if valid_acknowledgment(lines, broken_line) is not None:
        return None
    return first.envelope["new_file"]["unread"], broken_line


def _acknowledge_first(pending: tuple, unread) -> str:
    """The refusal of a new file over unacknowledged lines never read: what to do, first."""
    names, broken_line = pending
    what = ("names the reading of the file before it as unknown" if names == UNKNOWN
            else f"names line(s) {', '.join(map(str, names))} of the file before it as never "
                 "read")
    if broken_line is not None:
        return (f"use --force: this file is broken at line {broken_line}, and its first record "
                f"{what}, not acknowledged before the break. An acknowledgment after a break does "
                "not count, so only --new-file --force starts the new file (that alert then ends "
                "without an acknowledgment; the journal keeps its rows): nothing changed")
    more = (f" (and line(s) {', '.join(map(str, unread))} of this file are not yet read by the "
            "service: after acknowledging, wait for its next cycle)"
            if unread and unread != UNKNOWN else "")
    return (f"acknowledge first (--acknowledge-unread), then start the new file: this file's "
            f"first record {what}, not acknowledged, and a new file now would end that alert "
            f"without an acknowledgment{more}: nothing changed")


def _store_state(runtime_db: str | Path) -> dict | None:
    """The session's source state from its runtime store, read read-only (never created); None
    when there is no store at all (no session has started on that state directory)."""
    db = Path(runtime_db)
    if not db.exists():
        return None
    con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        row = con.execute("SELECT value FROM source_state WHERE name='replay'").fetchone()
    except sqlite3.Error:
        row = None
    finally:
        con.close()
    return json.loads(row[0]) if row else {}


def unread_numbers(lines: list[Line], runtime_db: str | Path) -> list[int] | str:
    """The numbers of the lines of a file (as read) that the session's runtime store does NOT show
    as read; records are never read and never counted. Same file as the store's (its id, or its
    first line): the lines past the store's cursor, or none when the store shows the file broken
    (they would never act). Another file: all of them. No store at all: ``UNKNOWN`` when the file
    holds any line that is not a record (nothing can say what was read), else none."""
    state = _store_state(runtime_db)
    if state is None:
        return UNKNOWN if any(ln.record is None for ln in lines) else []
    if not lines:
        return []
    op = state.get("operator") or {}
    first = lines[0]
    same = (first.envelope is not None and first.envelope.get("file") == op.get("file")) \
        or first.sha256 == op.get("first")
    if same and op.get("broken"):
        return []
    start = int(state.get("next_line", 0)) if same else 0
    return [ln.number for ln in lines[start:] if ln.record is None]


def unread_lines(path: str | Path, runtime_db: str | Path) -> int:
    """How many complete lines of the file at ``path`` the session's runtime store does NOT show
    as read (``unread_numbers``; ``--new-file`` refuses while there are any: round 5, (d)); no
    store at all, or no file: 0."""
    p = Path(path)
    if not p.exists():
        return 0
    unread = unread_numbers(read_lines(p.read_bytes()), runtime_db)
    return 0 if unread == UNKNOWN else len(unread)


def start_new_file(path: str | Path) -> Path | None:
    """A NEW FILE, bare (the chain's primitive; the owner's writer starts its files with
    ``start_operator_file``, which records what it knew of the file it replaced): the current
    file, if any, is kept as evidence, untouched, renamed ``<name>.<UTC time>.kept`` beside it
    (under the writer's lock, so no line is appended to it meanwhile); an empty private file
    (0600) is created at ``path``. Returns the kept file's path (None when there was none). The
    service reads the new file from its first line once the writer has written it (a new file
    id)."""
    p = Path(path)
    kept = None
    if os.path.lexists(p):
        fd = _open_private(p)
        try:
            _lock(fd, p)
            kept = _keep_aside(p)
        finally:
            os.close(fd)
    _create(p, b"")
    return kept


def _keep_aside(p: Path) -> Path:
    """Rename the file at ``p`` (whose lock the caller holds) to ``<name>.<UTC time>.kept``."""
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    kept = p.with_name(f"{p.name}.{stamp}{KEPT_SUFFIX}")
    if os.path.lexists(kept):
        raise WriteRefused(f"{kept} exists: nothing changed; try again")
    os.rename(p, kept)
    return kept


def _create(p: Path, first_line: bytes) -> None:
    """A new private file (0600) at ``p``, never over another, holding ``first_line`` (ONE write;
    nothing for an empty file), synced."""
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        if first_line:
            written = os.write(fd, first_line)
            if written != len(first_line):
                raise OSError(errno.EIO, f"short write to {p}: {written} of {len(first_line)} "
                                         "bytes (start a new file)")
        os.fsync(fd)
    finally:
        os.close(fd)


def start_operator_file(path: str | Path, runtime_db: str | Path, *,
                        force: bool = False) -> dict:
    """THE OWNER'S NEW FILE (``--new-file``): under the writer's lock on the current file, a file
    that is not shown to be the writer's own (``own_file_problem``: empty, or a first line not
    the writer's) is refused (nothing changed) unless ``force``; then a file whose own first
    record names lines never read that no acknowledgment counts for (``unacknowledged_record``:
    a new file now would end their alert without one) is refused unless ``force``, the
    refusal saying what to do first (acknowledge; over a broken file, only ``--force``); then
    the lines the session's runtime store does not show as read are counted
    (``unread_numbers``); with any, it refuses (nothing changed) unless ``force``. Then the
    current file is kept as evidence (renamed beside it, untouched) and the new file is created
    holding ONE line, its first record: the new file's id, the time, the old file's id, its last
    line and the numbers of its unread lines, or "unknown" when no runtime store could say (the
    service announces those until the owner acknowledges them). Returns what it did."""
    p = Path(path)
    now = datetime.now(UTC)
    old_file, last_line, unread, kept, pending = None, 0, [], None, None
    if os.path.lexists(p):
        fd = _open_private(p)
        try:
            _lock(fd, p)
            raw = _read_all(fd)
            lines = read_lines(raw)
            problem = own_file_problem(raw)
            if problem and not force:
                raise WriteRefused(f"{p} {problem}: nothing changed. {NOT_OWN_ADVICE}")
            # a file that is not the writer's holds no instruction of it: nothing to lose
            unread = [] if problem else unread_numbers(lines, runtime_db)
            # its first record's lines never read, not acknowledged (the SECOND new file: it
            # would end their alert without an acknowledgment)
            pending = None if problem else unacknowledged_record(lines, runtime_db)
            if pending and not force:
                raise WriteRefused(_acknowledge_first(pending, unread))
            if unread and unread != UNKNOWN and not force:
                raise WriteRefused(
                    f"{len(unread)} line(s) of the current file are not yet read by the service "
                    f"(line(s) {', '.join(map(str, unread))}): nothing changed. Wait for its next "
                    "cycle, then start the new file; --force starts it anyway (those lines will "
                    "never be read, and the service alerts it until you acknowledge it)")
            first_id = lines[0].envelope.get("file") if lines and lines[0].envelope \
                and not problem else None
            old_file = first_id if isinstance(first_id, str) and _FILE_ID.match(first_id) else None
            last_line = len(lines)
            kept = _keep_aside(p)
        finally:
            os.close(fd)
    file_id = secrets.token_hex(16)
    record = {"at": now.isoformat(), "old_file": old_file, "old_last_line": last_line,
              "unread": unread}
    body = json.dumps({"operator_line": FORMAT, "file": file_id, "seq": 1, "prev": GENESIS,
                       "new_file": record},
                      ensure_ascii=True, separators=(",", ":")).encode("ascii")
    _create(p, body + b"\n")
    return {"new_file": str(p), "kept": str(kept) if kept else None, "file": file_id,
            "old_file": old_file, "old_last_line": last_line, "unread": unread,
            "ended_unacknowledged": pending[0] if pending else None}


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
        self._announced: str | None = None  # the first record announced since this reader opened
        # the current file's unread lines not acknowledged, as of the last poll that read it (the
        # announcement's fields), or None: what the service's operator step keeps alerted
        self.lines_never_read: dict | None = None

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
        record = (lines[0].envelope["new_file"] if lines and lines[0].record == "new_file"
                  else None)  # the writer's first record: what it knew of the file replaced
        if lines and self._other_file(lines[0], op, same_inode):
            if op.get("file") is not None or op.get("first") is not None \
                    or int(state.get("next_line", 0)):
                self.notices.append((NEW_FILE, {
                    "file": lines[0].envelope["file"] if lines[0].envelope else None,
                    "first": lines[0].sha256, "inode": inode, "old_file": op.get("file"),
                    "old_first": op.get("first"), "old_inode": op.get("inode"),
                    "old_head": op.get("head"), "old_lines_read": int(state.get("next_line", 0)),
                    "old_broken": op.get("broken"),
                    **({"old_last_line": record["old_last_line"], "old_unread": record["unread"]}
                       if record else {})}))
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
        if record is not None and record["unread"]:
            op, state = self._never_read(lines, record, op, state, now)
        else:
            self.lines_never_read = None
        stop = op.get("broken")
        released, self._verdicts = [], {}
        noted = seen = int(op.get("repeats_noted", 0))  # the last line labelled a repeat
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
            if problem is None and ln.number > noted:
                same = repeated(lines[:ln.number - 1], ln.post.text)
                if same:  # labelled for the journal; released and acted on as ever
                    noted = ln.number
                    self.notices.append((REPEATED_INSTRUCTION, {
                        "file": op.get("file"), "line": ln.number,
                        "repeat_of": same[-1].number, "earlier_lines": len(same)}))
            released.append((ln.post, {"next_line": ln.number, "head": ln.sha256}))
        if noted != seen:
            op = {**op, "repeats_noted": noted}
            state = {**state, "operator": op}
            self.store.put_source_state(self.name, state, now)
        self._pending.reset(released)
        return [p for p, _ in released]

    def _never_read(self, lines: list[Line], record: dict, op: dict, state: dict,
                    now) -> tuple[dict, dict]:
        """The file's first record names lines of the file it replaced that the service never
        read (or says their reading is unknown). Until the owner's acknowledgment (a record
        before any break), that is announced every time this reader opens the file: at its first
        poll (every start of the service) and at the switch to it; the acknowledgment is
        journaled once (persisted with the file's state). ``lines_never_read`` holds the
        unacknowledged lines after every poll, None once acknowledged."""
        broken = op.get("broken")
        ack = valid_acknowledgment(lines, broken["line"] if broken else None)
        first = lines[0]
        self.lines_never_read = None if ack is not None else {
            "file": first.envelope["file"], "started_at": record["at"],
            "old_file": record["old_file"], "old_last_line": record["old_last_line"],
            "unread": record["unread"]}
        if ack is None:
            if self._announced != first.sha256:
                self._announced = first.sha256
                self.notices.append((LINES_NEVER_READ, dict(self.lines_never_read)))
        elif op.get("acknowledged") != ack.number:
            op = {**op, "acknowledged": ack.number}
            state = {**state, "operator": op}
            self.store.put_source_state(self.name, state, now)
            self.notices.append((UNREAD_ACKNOWLEDGED, {
                "file": first.envelope["file"], "line": ack.number,
                "acknowledged_at": ack.envelope["acknowledged"]["at"],
                "old_file": record["old_file"],
                "unread": record["unread"]}))
        return op, state

    def commit(self, post: SourcePost) -> None:
        update = self._pending.pop(post)
        state = self._state()
        op = {**(state.get("operator") or {}), "head": update["head"], "seq": update["next_line"]}
        self.store.put_source_state(self.name, {**state, "next_line": update["next_line"],
                                                "operator": op}, self.clock())


__all__ = ["CHAIN_BROKEN", "FORMAT", "GENESIS", "KEPT_SUFFIX", "KEYS", "LINES_NEVER_READ",
           "LOCK_WAIT_SECONDS", "NEW_FILE", "NOT_OWN_ADVICE", "RECORDS", "REPEATED_INSTRUCTION",
           "STAMP_BEFORE_PREVIOUS", "UNKNOWN", "UNREAD_ACKNOWLEDGED", "Line", "OperatorLineSource",
           "WriteRefused", "acknowledge_unread", "append_line", "chain_break", "complete_lines",
           "line_sha256", "own_file_problem", "read_line", "read_lines", "repeated",
           "start_new_file", "start_operator_file", "unacknowledged_record", "unread_lines",
           "unread_numbers", "valid_acknowledgment", "write_instruction"]
