"""Source adapters: where posts come from, in publication order, behind a durable cursor.

``SourceAdapter.poll()`` returns the posts after the committed cursor. It does not move the cursor:
the service calls ``commit(post)`` once a post has been fully processed and journaled, in order. A
restart therefore re-polls exactly the posts that were not committed (nothing is skipped), and the
replay's once-only ledger turns the one post that may have been processed but not committed into a
recorded duplicate (no second order).

Two implementations:

* ``ReplayFileSource`` reads a JSONL file of ``SourcePost`` objects or G0 archive records (invented
  fixtures, or an approved historical replay). With a compression factor it releases posts in
  compressed real time and rebases their timestamps onto the service clock.
* ``XTimelineSource`` polls the publisher's X user timeline under the subscriber's user-context
  OAuth 2.0 token (ported from docs/research/g0_x_probe/x_probe.py). The HTTP call and the token
  store are injected; tests run against fakes and nothing here opens a socket unless the caller
  passes ``UrllibTransport``.
"""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import math
import os
import re
import stat
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic import ValidationError

from tradingbot.runtime.store import RuntimeStore
from tradingbot.source_events import Provenance, SourcePost, snowflake_time

Clock = Callable[[], datetime]


class SourceError(RuntimeError):
    """The source could not be read this time. Nothing was consumed; retry after backoff."""

    def __init__(self, message: str, *, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class SourceAuthError(SourceError):
    """The credentials were refused (401/403) or could not be refreshed."""


class SourceRateLimited(SourceError):
    """The API quota is spent; ``retry_after`` says when the window resets."""


class SourceGap(SourceError):
    """The source cannot guarantee it returned every post since the cursor; nothing is passed on."""


@runtime_checkable
class SourceAdapter(Protocol):
    name: str
    # True when posts arrive in real time (decisions use the service clock); False for historical
    # replay (decisions use available_at + lag, exactly like tkl_interpreter.replay_posts).
    realtime: bool

    def poll(self) -> list[SourcePost]: ...

    def commit(self, post: SourcePost) -> None: ...

    def cursor(self) -> str | None: ...

    def next_poll_delay(self, cadence: float) -> float: ...


class _Pending:
    """Posts handed out by the last poll, committed strictly in order."""

    def __init__(self):
        self.items: list[tuple[SourcePost, dict]] = []

    def reset(self, items: list[tuple[SourcePost, dict]]) -> None:
        self.items = list(items)

    def pop(self, post: SourcePost) -> dict:
        if not self.items or self.items[0][0] is not post:
            raise ValueError("posts must be committed in the order poll() returned them")
        return self.items.pop(0)[1]


# ============================================================================= replay file


def parse_post_line(
    record: dict, *, expected_author_id: str | None, provenance: Provenance
) -> SourcePost:
    if "schema_version" in record or ("source_id" in record and "post_id" in record):
        return SourcePost.model_validate(record)
    if "id" in record and "created_at" in record:
        if expected_author_id is None:
            raise SourceError("G0 archive records need expected_author_id to verify the author")
        return SourcePost.from_g0_record(
            record, expected_author_id=expected_author_id, provenance=provenance
        )
    raise SourceError("unsupported record shape (neither SourcePost nor G0 archive record)")


class PrivateFileError(ValueError):
    """A file that must be private is not: a symlink, not a regular file, owned by another user,
    or open to the group or others (nothing in it was used)."""


def read_private_file(path: str | Path) -> bytes:
    """``path``'s bytes, read through ONE descriptor after the checks the order config is held to
    (``ibkr.config``): no symlink (also not raced into one), a regular file, owned by the user
    running this process, no group or other permission bit (mode 0600). ``PrivateFileError``
    otherwise; ``OSError`` when it cannot be read."""
    p = Path(path)
    st = os.lstat(p)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise PrivateFileError(f"{p} must be a regular file, not a symlink")
    fd = os.open(p, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())  # the descriptor read is the one checked
        if not stat.S_ISREG(st.st_mode):
            raise PrivateFileError(f"{p} is not a regular file")
        if st.st_uid != os.getuid():
            raise PrivateFileError(f"{p} must be owned by the user running the service")
        if st.st_mode & 0o077:
            raise PrivateFileError(f"{p} must not be group/world accessible (chmod 600; it has "
                                   f"mode {stat.S_IMODE(st.st_mode):o})")
        return fh.read()


class ReplayFileSource:
    """JSONL posts in file order. The cursor is the number of lines consumed; a malformed line stops
    the source (SourceError) rather than being skipped. ``private`` (paper mode): the file is read
    only while it is the user's own and not readable by others (``read_private_file``), at every
    poll; otherwise the poll fails (SourceError) and nothing is read."""

    realtime: bool

    def __init__(
        self,
        path: str | Path,
        store: RuntimeStore,
        *,
        clock: Clock | None = None,
        compression: float | None = None,
        expected_author_id: str | None = None,
        provenance: Provenance = Provenance.SYNTHETIC,
        name: str = "replay",
        private: bool = False,
    ):
        if compression is not None and compression <= 0:
            raise ValueError("compression must be positive")
        self.private = private
        self.path = Path(path)
        self.store = store
        self.clock = clock or (lambda: datetime.now(UTC))
        self.compression = compression
        self.realtime = compression is not None
        self.expected_author_id = expected_author_id
        self.provenance = provenance
        self.name = name
        self._pending = _Pending()

    def _state(self) -> dict:
        return self.store.source_state(self.name)

    def cursor(self) -> str | None:
        return str(self._state().get("next_line", 0))

    def next_poll_delay(self, cadence: float) -> float:
        return cadence

    def _read(self, start: int) -> list[tuple[int, SourcePost]]:
        if self.private:  # paper mode: read only while private, through the checked descriptor
            try:
                lines = read_private_file(self.path).decode("utf-8").splitlines()
            except PrivateFileError as exc:
                raise SourceError(f"replay file refused: {exc}") from None
            except (OSError, UnicodeDecodeError) as exc:
                raise SourceError(f"replay file unreadable: {type(exc).__name__}") from None
        else:
            try:
                lines = self.path.read_text(encoding="utf-8").splitlines()
            except OSError as exc:
                raise SourceError(f"replay file unreadable: {type(exc).__name__}") from None
        out = []
        for index in range(start, len(lines)):
            line = lines[index].strip()
            if not line:
                continue
            try:
                post = parse_post_line(
                    json.loads(line),
                    expected_author_id=self.expected_author_id,
                    provenance=self.provenance,
                )
            except (json.JSONDecodeError, ValidationError, ValueError) as exc:
                raise SourceError(
                    f"replay file line {index + 1} is not a valid post ({type(exc).__name__})"
                ) from None
            out.append((index, post))
        return out

    def poll(self) -> list[SourcePost]:
        state = self._state()
        start = int(state.get("next_line", 0))
        items = self._read(start)
        now = self.clock()
        if self.compression is None:
            self._pending.reset([(p, {"next_line": i + 1}) for i, p in items])
            return [p for p, _ in self._pending.items]
        if items and "anchor" not in state:
            # The first post of the file defines time zero; the anchor survives restarts.
            state = {
                **state,
                "anchor": now.isoformat(),
                "origin": items[0][1].available_at.isoformat(),
            }
            self.store.put_source_state(self.name, state, now)
        released = []
        if items:
            anchor = datetime.fromisoformat(state["anchor"])
            origin = datetime.fromisoformat(state["origin"])

            def shift(t: datetime) -> datetime:
                return anchor + timedelta(seconds=(t - origin).total_seconds() / self.compression)

            for index, post in items:
                release = shift(post.available_at)
                if release > now:
                    break  # in order: nothing after a post that is not yet due
                update = {
                    "published_at": shift(post.published_at),
                    "revised_at": shift(post.revised_at) if post.revised_at else None,
                    "received_at": now,
                }
                rebased = SourcePost.model_validate({**post.model_dump(), **update})
                released.append((rebased, {**state, "next_line": index + 1}))
        self._pending.reset(released)
        return [p for p, _ in released]

    def commit(self, post: SourcePost) -> None:
        update = self._pending.pop(post)
        state = {**self._state(), **{k: v for k, v in update.items() if k == "next_line"}}
        self.store.put_source_state(self.name, state, self.clock())


# ============================================================================= the collector's handoff

# The S&P 500 record's collector (``eval_tools/sp500/collect.py`` in the workspace, outside this
# repository) is the ONE reader of the publisher's timeline: through ``XTimelineSource`` it writes
# each delivered post version ONCE, with this machine's receipt time, to its private delivery file
# (JSONL, 0600 in a 0700 folder), the owner's sealed review's input. Its ordinary handoff: a
# ``POST`` line per version, plus the event lines below. Paper mode may FOLLOW that file
# (``format = "sp500_delivery"``, DECIDED 76) instead of a second reader of the timeline.
DELIVERY_EVENT_KINDS = frozenset({"START_POINT", "START", "STOP", "GAP", "GAP_END"})
# A delivery line carries no author id, only the collector's author check (``author_verified``).
DELIVERY_AUTHOR_VERIFIED = "VERIFIED_BY_THE_DELIVERY"
DELIVERY_AUTHOR_NOT_VERIFIED = "NOT_VERIFIED_BY_THE_DELIVERY"
# The collector's three checks of a version, each written as JSON true or false (``post_line``).
# Anything else (1, "true", null, a missing key) is not the collector's word: the line stops the
# source (the review of 1a02580, F1 and C1: "true" or 1 must never read as "not a repost").
DELIVERY_FLAGS = ("author_verified", "text_complete", "is_repost")


# THE POST ID'S OWN TIME (C6; the review of 1a02580, F3). An X post id is a snowflake: it carries
# the moment X created that version, to the millisecond (``snowflake_time``). Revision 1: its id's
# time is its publication; an edit: its root's id is the publication and its own id the edit. X's
# ``created_at``, from which the collector takes those times, is the id's time cut to the second,
# so an honest line differs by less than 1 s. A line whose times differ from its ids' by more than
# this tolerance is not trusted (a collector defect could write the receipt or the edit time into
# ``published_at`` and make a late post look fresh): the source stops at it. Whatever the
# tolerance, a re-dated post can look at most that much younger than it is, so 2 s bounds what the
# 90-second rule can be misled by to 2.2%. PROPOSED by DLV2; the owner's number in the end.
DELIVERY_ID_TIME_TOLERANCE_SECONDS = 2.0


def id_time_problem(post: SourcePost) -> str | None:
    """Why ``post``'s times disagree with its ids' own times (C6), as a code, or None."""
    if post.revision == 1:
        pairs = [("post_id", post.post_id, post.published_at)]
    else:
        pairs = [("source_id", post.source_id, post.published_at),
                 ("post_id", post.post_id, post.revised_at)]
    for name, pid, when in pairs:
        if when is None:
            return "EDIT_WITHOUT_REVISED_AT"
        if not (pid.isascii() and pid.isdigit()):
            return f"ID_NOT_A_SNOWFLAKE:{name}"
        off = (snowflake_time(pid) - when).total_seconds()
        if abs(off) > DELIVERY_ID_TIME_TOLERANCE_SECONDS:
            return f"ID_TIME_MISMATCH:{name}:{off:+.3f}s"
    return None


class DeliveryLineError(ValueError):
    """A delivery line that is not the collector's: ``code`` says why, by field name only (never
    a value of the line)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def delivery_post(record: dict, *, expected_author_id: str | None) -> SourcePost:
    """One ``POST`` line of the collector's delivery file as the ``SourcePost`` its source built
    before writing it: the version's ``post_id``, its root ``source_id``, the ``revision``,
    ``published_at`` (the ORIGINAL publication, also for an edit), ``revised_at`` and the
    collector's ``received_at`` travel unchanged. ``verified_author`` is the collector's author
    check; a verified post carries ``expected_author_id`` (the publisher's), an unverified one a
    fixed code (the gateway blocks it on ``verified_author``). The three checks
    (``DELIVERY_FLAGS``) must be real booleans, and the times must agree with the ids' own
    (``id_time_problem``). Raises on a missing or invalid field (the caller stops the source)."""
    for key in DELIVERY_FLAGS:
        if type(record.get(key)) is not bool:  # missing, null, 1, "true": not the collector's
            raise DeliveryLineError(f"NOT_A_BOOLEAN:{key}")
    post = _delivery_source_post(record, expected_author_id=expected_author_id)
    problem = id_time_problem(post)
    if problem is not None:
        raise DeliveryLineError(problem)
    return post


def _delivery_source_post(record: dict, *, expected_author_id: str | None) -> SourcePost:
    verified = record["author_verified"]
    author = (expected_author_id or DELIVERY_AUTHOR_VERIFIED) if verified \
        else DELIVERY_AUTHOR_NOT_VERIFIED
    return SourcePost.model_validate({
        "source_id": record["source_id"], "post_id": record["post_id"],
        "revision": record["revision"], "author_id": author, "verified_author": verified,
        "text": record["text"], "text_complete": record["text_complete"],
        "is_repost": record["is_repost"], "published_at": record["published_at"],
        "revised_at": record["revised_at"], "received_at": record["received_at"],
        "provenance": Provenance.LIVE_API_USER_CONTEXT,
        "conversation_id": record.get("conversation_id"),
        "links": record.get("links") or [], "media": record.get("media") or []})


# When the delivery source stops following its file (the before-session items of the review of
# 1a02580): the alert kind of the plain-words condition (raised by the service, kept open while the
# stop lasts), and the journal events of a stop and of its end (one each per stop, across restarts).
DELIVERY_SOURCE_STOPPED = "DELIVERY_SOURCE_STOPPED"
DELIVERY_SOURCE_RESUMED = "DELIVERY_SOURCE_RESUMED"
DELIVERY_STOPPED_KEY = "DELIVERY:STOPPED"
DELIVERY_STOPPED_TITLE = "Delivery file: the runtime stopped reading posts"
# THE CAPS (C4). A line: the longest post the model accepts is 20,000 characters, at most about
# 120,000 bytes once written as JSON (4 bytes a character in UTF-8, 6 for an escaped control
# character), plus its other fields; 256 KiB leaves twice that. The file: it is read, hashed and
# parsed whole at every poll; 16 MiB is about 9,700 lines of 1.7 KB, and a poll over a full 16 MiB
# file of invented lines took about 60 ms on the owner's machine (DLV2, 3 December 2026).
DELIVERY_MAX_LINE_BYTES = 256 * 1024
DELIVERY_MAX_FILE_BYTES = 16 * 1024 * 1024
# Every stop leaves the same facts true; the message names the file, the line and what happened.
DELIVERY_UNCHANGED = ("The runtime stopped following the file: no further post is read from it, "
                      "nothing already decided is undone, and positions and their exits at the "
                      "broker are unchanged.")


# THE COLLECTOR'S OWN LINES (C3): every event line is journaled once, by its line number, with its
# codes, times and counts only (``DELIVERY_COLLECTOR_EVENT``); the collector's state they show is
# named as a condition while it lasts: stopped (a STOP after its last START, or no START at all),
# its reads failing (a GAP not yet followed by a GAP_END), or running in test mode (invented
# posts). A stopped collector no longer looks like "no posts".
DELIVERY_COLLECTOR_EVENT = "DELIVERY_COLLECTOR_EVENT"
DELIVERY_COLLECTOR_STOPPED = "DELIVERY_COLLECTOR_STOPPED"
DELIVERY_COLLECTOR_GAP = "DELIVERY_COLLECTOR_GAP"
DELIVERY_COLLECTOR_TEST_MODE = "DELIVERY_COLLECTOR_TEST_MODE"
# The fields of each event line that are journaled (the collector's ``set_start`` and ``run``).
_COLLECTOR_FIELDS = ("at", "code", "from", "to", "retry_after", "test", "mode", "since_id_set",
                     "cadence_regular_seconds", "cadence_outside_seconds", "tool_version")
_CODE_LIKE = re.compile(r"^[A-Za-z0-9_:.+/-]{0,64}$")  # codes and times: no space, no sentence


def _code_only(value):
    """A journaled value: a number, a boolean, null, or a short code or time; anything else (a
    line is not trusted to carry only codes) is replaced, never copied."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str) and _CODE_LIKE.match(value):
        return value
    return "<not a code>"


def collector_fields(record: dict) -> dict:
    """An event line's journaled fields (codes, times and counts only)."""
    return {"kind": _code_only(record.get("kind")),
            **{k: _code_only(record[k]) for k in _COLLECTOR_FIELDS if k in record}}


def collector_conditions(events: list[tuple[int, dict]], path: Path) -> dict:
    """The collector's state as its event lines show it, as plain-words conditions."""
    out: dict[str, tuple[str, str, str]] = {}
    runs = [(i, r) for i, r in events if r.get("kind") in ("START", "STOP")]
    starts = [(i, r) for i, r in runs if r.get("kind") == "START"]
    gaps = [(i, r) for i, r in events if r.get("kind") in ("GAP", "GAP_END")]
    unchanged = ("The runtime keeps reading the file; positions and their exits at the broker are "
                 "unchanged.")
    if not runs:
        out["DELIVERY:COLLECTOR_STOPPED"] = (
            DELIVERY_COLLECTOR_STOPPED, "S&P 500 collector: not delivering",
            (f"The delivery file {path} holds no START line: the S&P 500 collector has not "
             "started delivering to it, so no post can reach this paper session. A collector "
             f"that is not running is not \"no posts\". {unchanged} Start the collector, or end "
             "the session."))
    elif runs[-1][1].get("kind") == "STOP":
        i, r = runs[-1]
        f = collector_fields(r)
        out["DELIVERY:COLLECTOR_STOPPED"] = (
            DELIVERY_COLLECTOR_STOPPED, "S&P 500 collector: stopped",
            (f"The S&P 500 collector stopped delivering at {f.get('at')} (code {f.get('code')}; "
             f"line {i + 1} of the delivery file {path}). No post published since can reach this "
             "paper session until the collector starts again: a stopped collector is not \"no "
             f"posts\". {unchanged} Start the collector again, or end the session."))
    if gaps and gaps[-1][1].get("kind") == "GAP":
        i, r = gaps[-1]
        f = collector_fields(r)
        out["DELIVERY:COLLECTOR_GAP"] = (
            DELIVERY_COLLECTOR_GAP, "S&P 500 collector: its reads are failing",
            ("The S&P 500 collector's reads of the timeline have been failing since "
             f"{f.get('at')} (code {f.get('code')}; its last good read {f.get('from')}; line "
             f"{i + 1} of the delivery file {path}). Posts published meanwhile reach this paper "
             "session late or not at all, and a post read more than 90 seconds after its "
             f"publication is refused as stale. {unchanged} Check the collector (its allowance, "
             "its credentials, the rate limit), or end the session."))
    if starts and starts[-1][1].get("test") is True:
        i, r = starts[-1]
        f = collector_fields(r)
        out["DELIVERY:COLLECTOR_TEST"] = (
            DELIVERY_COLLECTOR_TEST_MODE, "S&P 500 collector: TEST MODE",
            (f"The S&P 500 collector writing the delivery file {path} started in TEST MODE at "
             f"{f.get('at')} (line {i + 1}): its posts are invented, not the publisher's, and "
             "this paper session acts on them like any other. End the session unless it is a "
             "rehearsal."))
    return out


class DeliveryStop(Exception):
    """The delivery source stops at ``line`` (1-based) for ``code``; ``message`` says it in plain
    words for the owner (the file, the line, what happened, what the runtime did, what to do;
    never a value of a line)."""

    def __init__(self, code: str, line: int, message: str):
        super().__init__(f"{code} at line {line}")
        self.code, self.line, self.message = code, line, message


class DeliveryFileSource(ReplayFileSource):
    """The collector's delivery file, followed as it grows (paper mode's handoff, DECIDED 76).

    The replay file's rules, unchanged: read only while it is the user's own regular file, no
    symlink, not readable by others (``read_private_file``, at every poll; refused otherwise and
    nothing read), the cursor the number of lines consumed, committed post by post, a malformed
    line stops the source. In addition: only ``POST`` lines are posts (the collector's event lines
    are skipped); an unterminated last line is a write in progress and is not read yet; a version
    whose ``post_id`` is already on an earlier line is skipped (the first line wins, the
    collector's own rule), so a version delivered twice is passed on once. Posts are live
    (``LIVE_API_USER_CONTEXT``): the service decides at its own clock, the 90-second rule on the
    publication time. Reads that one file only.

    THE CONSUMED PREFIX (C2): with each committed post the source's own state keeps the bytes
    consumed so far (``consumed_bytes``: the file up to the end of that post's line) and their
    SHA-256 (``consumed_sha256``). At every poll, before anything is read, the file must still
    begin with exactly those bytes: a file shortened, rotated or replaced (``FILE_SHRUNK``,
    ``FILE_REWRITTEN``) stops the source, as does a state that records lines read without their
    bytes (``STATE_WITHOUT_PREFIX``). A STOP raises ``SourceError`` at every poll while it lasts
    and names a plain-words condition (``alert_conditions``, alerted by the service at once); it is
    journaled once (``DELIVERY_SOURCE_STOPPED``), and its end too (``DELIVERY_SOURCE_RESUMED``)."""

    def __init__(
        self,
        path: str | Path,
        store: RuntimeStore,
        *,
        clock: Clock | None = None,
        expected_author_id: str | None = None,
        name: str = "sp500_delivery",
    ):
        super().__init__(path, store, clock=clock, expected_author_id=expected_author_id,
                         provenance=Provenance.LIVE_API_USER_CONTEXT, name=name, private=True)
        self.realtime = True
        self._stopped: DeliveryStop | None = None  # the stop found at the last poll
        self._collector: dict[str, tuple[str, str, str]] = {}  # as its lines showed it (C3)

    # ------------------------------------------------------------------ conditions
    def alert_conditions(self) -> dict[str, tuple[str, str, str]]:
        """The conditions true at the last poll, in plain words (``RuntimeService`` alerts them):
        the collector's state as its lines show it (C3) and this source's own stop."""
        out = dict(self._collector)
        if self._stopped is not None:
            out[DELIVERY_STOPPED_KEY] = (DELIVERY_SOURCE_STOPPED, DELIVERY_STOPPED_TITLE,
                                         self._stopped.message)
        return out

    def _note_collector(self, events: list[tuple[int, dict]], seen: int) -> None:
        """C3: each of the collector's event lines journaled once (by its line number, also across
        restarts: ``events_journaled`` in the source's state), and its state named."""
        state = self._state()
        done = int(state.get("events_journaled", 0))
        now = self.clock()
        for index, record in events:
            if index >= done:
                fields = collector_fields(record)
                self.store.event(now, DELIVERY_COLLECTOR_EVENT, file=str(self.path),
                                 line=index + 1, kind=fields.pop("kind"), fields=fields)
        if seen > done:
            self.store.put_source_state(self.name, {**state, "events_journaled": seen}, now)
        self._collector = collector_conditions(events, self.path)

    def _stop(self, stop: DeliveryStop) -> None:
        self._stopped = stop
        state = self._state()
        recorded = {"code": stop.code, "line": stop.line}
        if state.get("stopped") != recorded:  # journaled once per stop, also across restarts
            now = self.clock()
            self.store.event(now, DELIVERY_SOURCE_STOPPED, file=str(self.path), **recorded)
            self.store.put_source_state(self.name, {**state, "stopped": recorded}, now)

    def _resume(self) -> None:
        self._stopped = None
        state = self._state()
        if state.get("stopped") is not None:
            now = self.clock()
            self.store.event(now, DELIVERY_SOURCE_RESUMED, file=str(self.path),
                             was=state["stopped"])
            self.store.put_source_state(
                self.name, {k: v for k, v in state.items() if k != "stopped"}, now)

    # ------------------------------------------------------------------ reading
    def poll(self) -> list[SourcePost]:
        """C4: a bad line hands out the valid posts before it, then stops the source (the next
        poll raises); EVERY exception becomes this source's own ``SourceError`` and a stop."""
        state = self._state()
        try:
            items, events, seen, bad = self._scan(state)
        except SourceError:  # the owner-only rule, an unreadable file: refused, nothing read
            self._pending.reset([])
            raise
        except DeliveryStop as stop:
            self._halt_reading(stop)
        except Exception as exc:  # noqa: BLE001 - every exception is this source's own (C4)
            line = int(state.get("next_line", 0)) + 1
            self._halt_reading(DeliveryStop(f"UNEXPECTED:{type(exc).__name__}", line, (
                f"The runtime could not read the delivery file {self.path} "
                f"({type(exc).__name__}; code UNEXPECTED). {DELIVERY_UNCHANGED} Engage the HALT "
                "and end the session, and keep the file for the review.")))
        self._note_collector(events, seen)
        if bad is None:
            self._resume()
        elif not items:
            self._halt_reading(bad)
        else:
            self._stop(bad)  # the posts before it now; the next poll raises
        self._pending.reset(items)
        return [p for p, _ in items]

    def _halt_reading(self, stop: DeliveryStop) -> None:
        self._pending.reset([])
        self._stop(stop)
        raise SourceError(f"delivery file stopped: {stop.code} at line {stop.line} "
                          "(see the DELIVERY_SOURCE_STOPPED alert)") from None

    def _bad_line(self, index: int, why: str) -> DeliveryStop:
        code = why.split(":", 1)[0]
        update = {
            "UNKNOWN_KIND": " It is of a kind this runtime does not know: perhaps the collector "
                            "was updated, and this runtime must be updated to read it.",
            "ID_TIME_MISMATCH": " Its times differ from its post ids' own times by more than "
                                f"{DELIVERY_ID_TIME_TOLERANCE_SECONDS:g} s, so they cannot be "
                                "trusted for the 90-second rule (a late post could look fresh).",
        }.get(code, "")
        return DeliveryStop(why, index + 1, (
            f"Line {index + 1} of the delivery file {self.path} is not a valid delivery line "
            f"({why}).{update} Every valid post before it has been read; no post at or after "
            f"line {index + 1} is read. {DELIVERY_UNCHANGED} Repair or remove line {index + 1} "
            "of the collector's file, or engage the HALT and end the session."))

    def commit(self, post: SourcePost) -> None:
        update = self._pending.pop(post)
        self.store.put_source_state(self.name, {**self._state(), **update}, self.clock())

    def _prefix_problem(self, data: bytes, state: dict) -> DeliveryStop | None:
        """THE CONSUMED PREFIX (C2): the file must begin with the bytes already consumed."""
        lines = int(state.get("next_line", 0))
        consumed = state.get("consumed_bytes")
        if consumed is None:
            if lines == 0:
                return None
            return DeliveryStop("STATE_WITHOUT_PREFIX", lines, (
                f"This runtime's state records {lines} lines read from the delivery file "
                f"{self.path} but not the bytes they held, so it cannot tell whether the file was "
                f"replaced (code STATE_WITHOUT_PREFIX). {DELIVERY_UNCHANGED} Start the session "
                "again with a new state directory."))
        if len(data) < consumed:
            code, what = "FILE_SHRUNK", "is now shorter than"
        elif hashlib.sha256(data[:consumed]).hexdigest() != state.get("consumed_sha256"):
            code, what = "FILE_REWRITTEN", "no longer begins with"
        else:
            return None
        return DeliveryStop(code, lines, (
            f"The delivery file {self.path} {what} the {lines} lines ({consumed} bytes) this "
            f"runtime has already read: it was shortened, rotated or replaced (code {code}). "
            f"{DELIVERY_UNCHANGED} Put the collector's original file back, or engage the HALT and "
            "end the session; a new session needs a new state directory."))

    def _size_problem(self, size: int, state: dict) -> DeliveryStop | None:
        """C4: the whole file is read at every poll, so its size is bounded."""
        if size <= DELIVERY_MAX_FILE_BYTES:
            return None
        return DeliveryStop("FILE_TOO_LARGE", int(state.get("next_line", 0)) + 1, (
            f"The delivery file {self.path} holds {size} bytes, more than the "
            f"{DELIVERY_MAX_FILE_BYTES} bytes this runtime reads (code FILE_TOO_LARGE); the "
            "collector's record window holds far less. " + DELIVERY_UNCHANGED
            + " Check the collector, then engage the HALT and end the session."))

    def _scan(self, state: dict):
        """(posts after the cursor, each with the source state its commit records; the collector's
        event lines (index, line) before the first bad line; the lines examined; the first bad
        line's stop at or after the cursor, or None). Raises ``DeliveryStop`` for a file too
        large, a consumed prefix that changed, or a bad line before the cursor."""
        try:
            problem = self._size_problem(os.lstat(self.path).st_size, state)
            if problem is not None:  # before reading it (and again below, as read)
                raise problem
            data = read_private_file(self.path)
        except PrivateFileError as exc:
            raise SourceError(f"delivery file refused: {exc}") from None
        except OSError as exc:
            raise SourceError(f"delivery file unreadable: {type(exc).__name__}") from None
        problem = self._size_problem(len(data), state) or self._prefix_problem(data, state)
        if problem is not None:
            raise problem
        start = int(state.get("next_line", 0))
        first: dict[str, int] = {}
        out, events = [], []
        digest, offset = hashlib.sha256(), 0
        lines = data.split(b"\n")
        tail = lines.pop()  # after the last newline: a write in progress, read once complete
        if len(tail) > DELIVERY_MAX_LINE_BYTES:
            lines.append(tail)  # no write in progress is that long: judged as a line
        for index, raw in enumerate(lines):
            offset += len(raw) + 1
            digest.update(raw + b"\n")
            why = None
            if len(raw) > DELIVERY_MAX_LINE_BYTES:
                why = "LINE_TOO_LONG"
            elif not raw.strip():
                continue
            else:
                try:
                    record = json.loads(raw)
                    kind = record.get("kind") if isinstance(record, dict) else None
                    if kind in DELIVERY_EVENT_KINDS:
                        events.append((index, record))
                        continue
                    if kind != "POST":
                        raise DeliveryLineError("UNKNOWN_KIND" if isinstance(record, dict)
                                                else "NOT_AN_OBJECT")
                    post = delivery_post(record, expected_author_id=self.expected_author_id)
                except Exception as exc:  # noqa: BLE001 - every exception is this source's own
                    why = _line_problem(exc)
            if why is not None:
                bad = self._bad_line(index, why)
                if index < start:  # a line already consumed no longer reads: nothing is read
                    raise bad
                return out, events, index, bad
            if first.setdefault(post.post_id, index) != index:
                continue  # this version is on an earlier line: passed on once
            if index >= start:
                out.append((post, {"next_line": index + 1, "consumed_bytes": offset,
                                   "consumed_sha256": digest.hexdigest()}))
        return out, events, len(lines), None


def _line_problem(exc: BaseException) -> str:
    """Why a line is not a delivery line, by code and field names only (never a value)."""
    if isinstance(exc, DeliveryLineError):
        return exc.code
    if isinstance(exc, UnicodeDecodeError):
        return "NOT_UTF8"
    if isinstance(exc, json.JSONDecodeError):
        return "NOT_JSON"
    if isinstance(exc, RecursionError):
        return "NESTED_TOO_DEEP"
    if isinstance(exc, ValidationError):
        fields = sorted({str(e["loc"][0]) for e in exc.errors() if e.get("loc")}
                        & set(SourcePost.model_fields))  # the model's own field names only
        return "INVALID_FIELD:" + ",".join(fields) if fields else "INVALID_FIELD"
    if isinstance(exc, KeyError):
        return f"MISSING_FIELD:{exc.args[0]}" if exc.args and isinstance(exc.args[0], str) \
            and _CODE_LIKE.match(exc.args[0]) else "MISSING_FIELD"
    return f"UNREADABLE:{type(exc).__name__}"


# ============================================================================= X user timeline

API = "https://api.x.com/2"
TOKEN_URL = "https://api.x.com/2/oauth2/token"
TWEET_FIELDS = (
    "created_at,edit_controls,edit_history_tweet_ids,referenced_tweets,attachments,"
    "conversation_id,in_reply_to_user_id,author_id,note_tweet"
)
# X is renaming tweet.* to post.*; try "tweet" naming first and fall back on a 400 (as the probe).
FIELD_NAMING = {
    "tweet": {"param": "tweet.fields", "fields": TWEET_FIELDS},
    "post": {"param": "post.fields", "fields": TWEET_FIELDS.replace("note_tweet", "note_post")},
}
EXPANSIONS = "attachments.media_keys,referenced_tweets.id"
MEDIA_FIELDS = "media_key,type,url,preview_image_url,variants"
MEDIA_TYPES = frozenset({"photo", "video", "animated_gif"})
# A note-less body that ends in an ellipsis, optionally followed by X's own t.co link, was cut off.
TRUNCATED_RE = re.compile(r"…\s*(?:https://t\.co/\w+\s*)?$")


@dataclass
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes


class HttpTransport(Protocol):
    def __call__(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
        timeout: float = 20.0,
    ) -> HttpResponse: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # credentials and token-exchange bodies stay at the original endpoint


class UrllibTransport:
    """Standard-library HTTPS, as the probe: no redirects, credentials only to the X API origin."""

    def __call__(self, method, url, *, headers=None, data=None, timeout=20.0) -> HttpResponse:
        if (headers or data) and urllib.parse.urlsplit(url)[:2] != ("https", "api.x.com"):
            raise ValueError("credentialed requests require the X API origin")
        req = urllib.request.Request(url, method=method, headers=headers or {}, data=data)
        try:
            with urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout) as resp:
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                return HttpResponse(resp.status, hdrs, resp.read())
        except urllib.error.HTTPError as exc:
            hdrs = {k.lower(): v for k, v in exc.headers.items()}
            return HttpResponse(exc.code, hdrs, exc.read())


class TokenStore(Protocol):
    def load(self) -> dict: ...

    def save(self, tokens: dict) -> None: ...

    @contextmanager
    def locked(self): ...


def _private_dir_problem(directory: Path) -> str | None:
    if directory.resolve() != directory:
        return "credential directory must be an absolute path without symlinks"
    if any(p.lower().startswith("dropbox") or p.lower() == "cloudstorage" for p in directory.parts):
        return "credential directory must be outside cloud storage"
    return None


def _check_private_file(path: Path) -> None:
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_nlink != 1
        or stat.S_IMODE(info.st_mode) != 0o600
    ):
        raise SourceAuthError("credential file must be a private single-link regular file (0600)")


class FileTokenStore:
    """OAuth tokens in a private local file, with the probe's protections: the directory must be
    owned by the user with mode 0700, outside cloud storage and without symlinks; the file must be
    a single-link regular file with mode 0600. Reads and refreshes are serialized with flock.
    Token values never appear in an exception message or a log."""

    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()

    @contextmanager
    def locked(self):
        directory = self.path.parent
        problem = _private_dir_problem(directory)
        if problem:
            raise SourceAuthError(problem)
        try:
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            raise SourceAuthError("credential directory unavailable") from None
        try:
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise SourceAuthError("credential directory must be private (0700)")
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def load(self) -> dict:
        try:
            _check_private_file(self.path)
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, encoding="utf-8") as f:
                tokens = json.load(f)
        except FileNotFoundError:
            raise SourceAuthError("no OAuth tokens in the private store") from None
        except (OSError, json.JSONDecodeError):
            raise SourceAuthError("OAuth token store unreadable") from None
        if not isinstance(tokens, dict) or not tokens.get("access_token"):
            raise SourceAuthError("OAuth token store holds no access token")
        return tokens

    def save(self, tokens: dict) -> None:
        with tempfile.NamedTemporaryFile(
            dir=self.path.parent, mode="w", delete=False, encoding="utf-8"
        ) as tmp:
            try:
                os.chmod(tmp.name, 0o600)
                json.dump(tokens, tmp)
                tmp.flush()
                os.fsync(tmp.fileno())
                tmp.close()
                os.replace(tmp.name, self.path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)


@dataclass(frozen=True)
class ClientCredentials:
    client_id: str
    client_secret: str | None = None

    def __repr__(self) -> str:  # never print the secret
        return "ClientCredentials(<redacted>)"


def load_client_credentials(path: str | Path) -> ClientCredentials:
    """The X app's client id (and optional secret) from a private JSON file named in config."""
    p = Path(path).expanduser()
    problem = _private_dir_problem(p.parent)
    if problem:
        raise SourceAuthError(problem)
    try:
        _check_private_file(p)
        raw = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SourceAuthError("client credentials file not found") from None
    except (OSError, json.JSONDecodeError):
        raise SourceAuthError("client credentials file unreadable") from None
    if not isinstance(raw, dict) or not isinstance(raw.get("client_id"), str):
        raise SourceAuthError("client credentials file has no client_id")
    return ClientCredentials(raw["client_id"], raw.get("client_secret") or None)


def newest_id(current: str | None, ids: list[str]) -> str | None:
    """since_id must be the numerically largest post id seen so far."""
    values = [int(i) for i in ids if i.isdigit()]
    if current and current.isdigit():
        values.append(int(current))
    return str(max(values)) if values else current


def effective_interval(
    requested: float, limit_per_15min: int | None, headroom: float = 0.8
) -> float:
    """The requested interval, or the slowest cadence the 15-minute quota allows with headroom."""
    if not limit_per_15min or limit_per_15min <= 0:
        return requested
    floor = 900.0 / (headroom * limit_per_15min)
    return requested if requested >= floor else math.ceil(floor * 10) / 10


def _int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def to_archive_record(raw: dict, media_by_key: dict[str, dict], observed_at: datetime) -> dict:
    """One API post as a G0 archive record (docs/research/G0_EVENT_SCHEMA.md, section 2)."""
    note = raw.get("note_tweet") or raw.get("note_post") or {}
    keys = (raw.get("attachments") or {}).get("media_keys", []) or []
    refs = raw.get("referenced_tweets") or []
    media = []
    for k in keys:
        m = media_by_key.get(k, {"media_key": k})
        if m.get("type", "photo") in MEDIA_TYPES:
            media.append(
                {
                    "media_key": k,
                    "type": m.get("type", "photo"),
                    "url": m.get("url") or m.get("preview_image_url"),
                }
            )
    return {
        "id": str(raw.get("id")),
        "author_id": str(raw.get("author_id") or "UNKNOWN"),
        "created_at": raw.get("created_at"),
        "conversation_id": raw.get("conversation_id"),
        "text": note.get("text") or raw.get("text", ""),
        "has_note": bool(note.get("text")),
        "short_text": raw.get("text", ""),
        "referenced": [{"type": r.get("type"), "id": r.get("id")} for r in refs],
        "edit_history_ids": raw.get("edit_history_tweet_ids") or [str(raw.get("id"))],
        "media": media,
        "observed_at": observed_at.isoformat(),
    }


class XTimelineSource:
    """GET /2/users/{author_id}/tweets with ``since_id``, under the subscriber's user token.

    * First run (no cursor): a baseline call learns the newest existing post id; posts that existed
      before the service started are never acted on.
    * Pagination: every page since the cursor is read before anything is passed on; more than
      ``max_pages`` raises ``SourceGap`` (never a silent skip).
    * Long posts: the body comes from ``note_tweet`` (or ``note_post``). A note-less body that ends
      in an ellipsis is passed on with ``text_complete = False``; the gateway holds it.
    * Edits: ``edit_history_tweet_ids`` makes an edit revision N of the original ``source_id``.
    * Author: ``verified_author`` is true only when the post's ``author_id`` equals the configured
      id (the endpoint pins it as well); anything else is passed on unverified and the gateway
      blocks it.
    * Rate limits: a 429 blocks polling until the reported reset; the cadence slows to what the
      15-minute quota allows with 20% headroom.
    """

    name = "x_timeline"
    realtime = True

    def __init__(
        self,
        *,
        author_id: str,
        token_store: TokenStore,
        client: ClientCredentials,
        transport: HttpTransport,
        store: RuntimeStore,
        clock: Clock | None = None,
        max_results: int = 100,
        max_pages: int = 10,
        wall_time: Callable[[], float] = time.time,
    ):
        if not author_id.isdigit():
            raise ValueError("author_id must be the numeric X user id")
        self.author_id = author_id
        self.token_store = token_store
        self.client = client
        self.transport = transport
        self.store = store
        self.clock = clock or (lambda: datetime.now(UTC))
        self.max_results = max(5, min(100, max_results))
        self.max_pages = max_pages
        self.wall_time = wall_time
        self._pending = _Pending()
        self.naming = "tweet"
        self.rate_limit: int | None = None
        self.rate_remaining: int | None = None
        self.rate_reset: int | None = None
        self.blocked_until: float | None = None
        self.author_mismatches = 0
        self.truncated_posts = 0

    # ------------------------------------------------------------------ cursor

    def cursor(self) -> str | None:
        return self.store.source_state(self.name).get("since_id")

    def next_poll_delay(self, cadence: float) -> float:
        delay = effective_interval(cadence, self.rate_limit)
        if self.rate_remaining == 0 and self.rate_reset:
            delay = max(delay, self.rate_reset - self.wall_time() + 1)
        return delay

    def commit(self, post: SourcePost) -> None:
        self._pending.pop(post)
        state = self.store.source_state(self.name)
        state["since_id"] = newest_id(state.get("since_id"), [post.post_id])
        self.store.put_source_state(self.name, state, self.clock())

    # ------------------------------------------------------------------ auth

    def _token_request(self, body: dict) -> dict:
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        if self.client.client_secret:
            pair = f"{self.client.client_id}:{self.client.client_secret}".encode()
            headers["Authorization"] = "Basic " + base64.b64encode(pair).decode()
        try:
            resp = self.transport(
                "POST", TOKEN_URL, headers=headers, data=urllib.parse.urlencode(body).encode()
            )
        except (OSError, urllib.error.URLError) as exc:
            raise SourceError(f"token refresh network error: {type(exc).__name__}") from None
        if resp.status != 200:
            raise SourceAuthError(f"token refresh refused (HTTP {resp.status})")
        try:
            payload = json.loads(resp.body)
        except json.JSONDecodeError:
            raise SourceAuthError("token endpoint returned no JSON") from None
        if not isinstance(payload, dict) or not payload.get("access_token"):
            raise SourceAuthError("token endpoint omitted the access token")
        return payload

    def _refresh(self, tokens: dict) -> dict:
        if not tokens.get("refresh_token"):
            raise SourceAuthError("refresh token missing; re-authorize")
        payload = self._token_request(
            {
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": self.client.client_id,
            }
        )
        payload.setdefault("refresh_token", tokens["refresh_token"])
        try:
            lifetime = float(payload.get("expires_in", 7200))
        except (TypeError, ValueError):
            raise SourceAuthError("token endpoint returned an invalid lifetime") from None
        payload["expires_at"] = self.wall_time() + lifetime - 60
        self.token_store.save(payload)
        return payload

    def _access_token(self, *, force_refresh: bool = False) -> str:
        with self.token_store.locked():
            tokens = self.token_store.load()
            if force_refresh or self.wall_time() >= float(tokens.get("expires_at", 0)):
                tokens = self._refresh(tokens)
            return tokens["access_token"]

    # ------------------------------------------------------------------ HTTP

    def _params(
        self,
        since_id: str | None,
        max_results: int,
        pagination: str | None,
        start_time: datetime | None = None,
    ) -> dict:
        scheme = FIELD_NAMING[self.naming]
        params = {
            "max_results": str(max_results),
            scheme["param"]: scheme["fields"],
            "expansions": EXPANSIONS,
            "media.fields": MEDIA_FIELDS,
        }
        if since_id:
            params["since_id"] = since_id
        if start_time is not None:
            params["start_time"] = start_time.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        if pagination:
            params["pagination_token"] = pagination
        return params

    def _get(self, params_for: Callable[[], dict], token: str) -> tuple[int, dict, dict]:
        def once() -> tuple[int, dict, dict]:
            url = f"{API}/users/{self.author_id}/tweets?{urllib.parse.urlencode(params_for())}"
            try:
                resp = self.transport("GET", url, headers={"Authorization": f"Bearer {token}"})
            except (OSError, urllib.error.URLError, TimeoutError) as exc:
                raise SourceError(f"network error: {type(exc).__name__}") from None
            try:
                body = json.loads(resp.body) if resp.body else {}
            except json.JSONDecodeError:
                body = {}
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, body

        status, headers, body = once()
        if status == 400 and self.naming == "tweet" and _field_naming_error(body):
            self.naming = "post"
            status, headers, body = once()
        return status, headers, body

    def _rate(self, headers: dict) -> None:
        self.rate_limit = _int(headers.get("x-rate-limit-limit")) or self.rate_limit
        self.rate_remaining = _int(headers.get("x-rate-limit-remaining"))
        self.rate_reset = _int(headers.get("x-rate-limit-reset"))

    def _check(self, status: int, headers: dict) -> None:
        self._rate(headers)
        if status == 429:
            reset = self.rate_reset or (self.wall_time() + 60)
            self.blocked_until = reset
            raise SourceRateLimited(
                "rate limited (HTTP 429)", retry_after=max(1.0, reset - self.wall_time() + 1)
            )
        if status in (401, 403):
            raise SourceAuthError(f"timeline access refused (HTTP {status})")
        if status != 200:
            raise SourceError(f"timeline call failed (HTTP {status})")

    # ------------------------------------------------------------------ poll

    def poll(self) -> list[SourcePost]:
        if self.blocked_until is not None and self.wall_time() < self.blocked_until:
            raise SourceRateLimited(
                "rate limit window not yet reset",
                retry_after=self.blocked_until - self.wall_time() + 1,
            )
        self.blocked_until = None
        token = self._access_token()
        state = self.store.source_state(self.name)
        since_id = self.cursor()
        if since_id == "0":
            since_id = None  # a store written before round 2 (F7): the empty baseline marker
        if since_id is None and not state.get("baseline_at"):
            self._baseline(token)
            self._pending.reset([])
            return []
        # Review F7: after an empty baseline there is no id to read from; the baseline time bounds
        # the read instead, so nothing that existed before the first run is ever passed on.
        floor = datetime.fromisoformat(state["baseline_at"]) if since_id is None else None
        raw_posts: list[dict] = []
        media_by_key: dict[str, dict] = {}
        pagination: str | None = None
        refreshed = False
        pages = 0
        while True:
            status, headers, body = self._get(
                lambda p=pagination: self._params(since_id, self.max_results, p, floor), token
            )
            if status == 401 and not refreshed:
                refreshed = True  # an access token revoked early: refresh once, then retry
                token = self._access_token(force_refresh=True)
                continue
            self._check(status, headers)
            pages += 1
            raw_posts.extend(body.get("data") or [])
            for m in (body.get("includes") or {}).get("media", []) or []:
                if m.get("media_key"):
                    media_by_key[m["media_key"]] = m
            pagination = (body.get("meta") or {}).get("next_token")
            if not pagination:
                break
            if pages >= self.max_pages:
                raise SourceGap(
                    f"more than {self.max_pages} pages of new posts since the cursor; refusing to "
                    "pass on a partial backlog"
                )
        received = self.clock()
        posts: dict[str, SourcePost] = {}
        for raw in raw_posts:
            pid = str(raw.get("id", ""))
            if not pid.isdigit() or (since_id and int(pid) <= int(since_id)) or pid in posts:
                continue  # defensive: never re-deliver at or before the cursor, never twice
            post = self._to_post(raw, media_by_key, received)
            if floor is not None and post.published_at < floor:
                continue  # existed before the baseline
            posts[pid] = post
        ordered = sorted(posts.values(), key=lambda p: int(p.post_id))
        self._pending.reset([(p, {}) for p in ordered])
        return list(ordered)

    def _baseline(self, token: str) -> None:
        status, headers, body = self._get(lambda: self._params(None, 5, None), token)
        self._check(status, headers)
        ids = [str(p.get("id")) for p in body.get("data") or [] if p.get("id")]
        state = self.store.source_state(self.name)
        # An account with no posts yet has no id to start from: the baseline time is the floor
        # (review F7; "0" used to let every older post through to the freshness rule).
        state["since_id"] = newest_id(None, ids)
        state["baseline_at"] = self.clock().isoformat()
        self.store.put_source_state(self.name, state, self.clock())

    def _to_post(self, raw: dict, media_by_key: dict, received: datetime) -> SourcePost:
        record = to_archive_record(raw, media_by_key, received)
        try:
            post = SourcePost.from_g0_record(
                record,
                expected_author_id=self.author_id,
                provenance=Provenance.LIVE_API_USER_CONTEXT,
                received_at=received,
            )
        except (ValidationError, ValueError, KeyError, TypeError):
            raise SourceError(f"post {record['id']} could not be mapped") from None
        if not post.verified_author:
            self.author_mismatches += 1
        if (
            post.text_complete
            and not record["has_note"]
            and TRUNCATED_RE.search(record["short_text"])
        ):
            post = post.model_copy(update={"text_complete": False})
        if not post.text_complete:
            self.truncated_posts += 1
        return post


def _field_naming_error(body: dict) -> bool:
    blob = json.dumps(body).lower()
    return any(k in blob for k in ("tweet.fields", "note_tweet", "tweet_fields"))
