"""Trading signal adjudication: the bundle, the reviewers file, the annotation log, the comparison
with the interpreter's reading and the frozen ground-truth versions (docs/ADJUDICATION_WORKSPACE.md;
contract: the adjudication workspace specification, version 1, and the rubric, version 2.1, whose
fields and checks live in ``adjudication_rubric`` and are enforced here on every append).

Pure (no Streamlit). Like ``vocab_recommend`` it must not import the runtime service, mapping,
execution, ``ibkr``, order-capable, storage or validator modules. Every private file is read
through the private-path guards (no link, link count 1, mode 0600) and every refusal is a constant
code, never a path or content.

* ``load_bundle(path, FULL)`` validates the whole bundle; ``load_bundle(path, RESTRICTED)`` never
  opens ``posts.jsonl`` or ``media/`` (it has no code path that does).
* ``append_annotation`` is the app's only write (chained like the recommendations log).
* ``freeze`` writes ``versions/ground_truth_v<N>.jsonl`` and its manifest (owner, local).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tomllib
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from tradingbot.runtime import adjudication_rubric as R
from tradingbot.runtime.vocab_recommend import (  # noqa: F401 - re-exported for the app
    LOCAL_IDENTITY_ENV,
    PUBLISHED_HOST_ENV,
    RecommendationError,
    Verification,
    _read_private,
    append_chained,
    clean_text,
    encode_line,
    request_identity,
    server_problem,
    verify_log,
)
from tradingbot.runtime.vocab_review import (  # noqa: F401 - PrivatePathError for the app
    _FAMILY_RE,
    PrivateDir,
    PrivatePathError,
    check_private_path,
    synced_folder_class,
)

BUNDLE_SCHEMA = "tradingbot.adjudication.bundle/1"
ANNOTATION_SCHEMA = "tradingbot.adjudication.annotation/1"
GROUND_TRUTH_SCHEMA = "tradingbot.adjudication.ground_truth/2"
GROUND_TRUTH_SCHEMA_1 = "tradingbot.adjudication.ground_truth/1"  # rubric-1 rows: sibling file
RUBRIC = R.RUBRIC_VERSION  # every new record carries "rubric": 2; none: rubric 1
DIR_ENV = "TRADINGBOT_ADJUDICATION_DIR"

# Closed value sets (section 3 of the specification; the export must use exactly these).
POST_LABELS = ("ACTIONABLE", "CONDITIONAL", "COMMENTARY", "RETROSPECTIVE", "UNRESOLVED")
ACTIONS = ("OPEN", "ADD", "MODIFY", "REDUCE", "CLOSE", "NONE")
SIDES = ("LONG", "SHORT", "NONE")
EFFECTS = ("OPENS", "INCREASES", "REDUCES", "CLOSES", "AMENDS_PROTECTION", "NONE")
# Price roles (specification 1.2, the owner's taxonomy), for every level and for entry.role.
PRICE_ROLES = ("CURRENT_MARKET", "INTENDED_ENTRY", "HISTORICAL_FILL", "AVERAGE_OR_COST_BASIS",
               "STOP", "TARGET", "CHART_LEVEL", "OTHER_CONTRACT_MONTH", "UNRESOLVED")
TABLE_ROLES = (*PRICE_ROLES, "NOT_A_PRICE")  # the reviewer's price table
ENTRY_ROLES = (*PRICE_ROLES, "NOT_STATED")
EXACTNESS = ("EXACT", "APPROXIMATE", "NOT_APPLICABLE")  # APPROXIMATE: an approximate quotation
CONTRACT_MONTHS = ("FRONT", "NEXT", "NAMED", "NOT_STATED", "NOT_APPLICABLE")
LEVEL_KEYS = ("role", "exactness", "contract_month")
TIMINGS = ("CURRENT", "HISTORICAL", "CONDITIONAL", "COMMENTARY", "UNCERTAIN")
HOLD_STATUSES = ("SENT", "HOLD", "BLOCK", "REFUSED", "HALTED", "UNRESOLVED", "EXCEPTION",
                 "REJECTED", "NO_TRADE", "RECONCILE", "NOT_DECIDED")
# Families: ``manifest.families`` plus these (specification 1.1).
FAMILY_EXTRA = ("OTHER", "UNKNOWN")
SETS, KINDS = ("DESIGN", "CHECK"), ("INSTRUCTION", "LABEL_ONLY")
HOLD_SCENARIOS, POSITION_STATES = ("SHIPPED", "FIVE_FAMILY"), ("OPEN", "FLAT")
# Section 4 and 5.
REVIEWER, APPROVER, FULL, RESTRICTED = "REVIEWER", "APPROVER", "FULL", "RESTRICTED"
INDEPENDENT, AFTER_REVEAL, APPROVAL = "INDEPENDENT", "AFTER_REVEAL", "APPROVAL"
# A marker, appended BEFORE the system's reading is served to a reviewer for an item: from then
# on that login can no longer write an INDEPENDENT reading of it (durable blind-first).
SYSTEM_SHOWN = "SYSTEM_SHOWN"
NOT_READ = "NOT_READ"  # a number of the post the system typed no level for (its own state)
# RESTRICTED: a free-text system field is shown only when it is a number, or exactly one family
# name of the manifest or one of these instrument words; anything else is withheld.
INSTRUMENT_WORDS = ("FUT", "FUTURE", "ETF", "INDEX", "SPOT", "CFD", "OPT", "OPTION", "STOCK",
                    "FRONT", "NEXT", "DIRECT")
_NUMBER = re.compile(r"^\d{1,9}(\.\d{1,8})?$")
WITHHELD = "WITHHELD_NOT_A_SYMBOL"
IGNORED_FILE = ".DS_Store"  # macOS Finder: ignored by the loader and by the bundle_id recipe
FREE_TEXT_FIELDS = ("instrument_as_read", "amendment_from", "amendment_to")
FREE_TEXT_MAPPING = ("reference_series", "proposed_execution_instrument")
YES_NO_UNSURE, YES_NO = ("YES", "NO", "UNSURE"), ("YES", "NO")
FLAGS = R.FLAGS  # the reviewer's flags (rubric 2 adds FORM_CANNOT_EXPRESS)
CONFIDENCE = ("HIGH", "MEDIUM", "LOW")
VERDICTS, OUTCOMES = R.VERDICTS, ("ACCEPT", "AMEND", "RETURN")
IDEA_FIXED = ("SAME_AS_PREVIOUS", "NEW_IDEA", "UNKNOWN")  # or "SEQUENCE:<sequence_id>"
MAX_NOTES, MAX_TEXT, MAX_MEDIA_BYTES = 2000, 80, 5 * 1024 * 1024

# The system's reading, flat (section 3 of the specification; "" = the system stated nothing).
SYSTEM_FIELDS = ("post_label", "timing", "action", "explicit", "family", "instrument_as_read",
                 "side", "position_state", "position_side", "position_last_stop", "effect",
                 "entry_price", "entry_role", "entry_exactness", "stop_price", "targets",
                 "amendment_field", "amendment_to", "amendment_from", "idea", "ambiguities")
SYSTEM_LABEL_ONLY = ("post_label", "timing", "ambiguities")
LEVELS = R.LEVELS  # the price table: reading[LEVELS] = [{row, role, exactness, contract_month,
#                                                         month_named}]
fields_for = R.fields_for
DEFAULT_SCOPE = 20
MAX_ADDITIONAL_SEQUENCES = 100  # the reviewers file's ``additional_sequences``

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
_CODE = re.compile(r"^[A-Z][A-Z0-9_:.]{0,63}$")
_MEDIA = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,100}\.(png|jpg|jpeg|gif|webp)$")
_PRICE = re.compile(r"^\d{1,9}(\.\d{1,8})?$")
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_MAGIC = (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a")


class AdjudicationError(ValueError):
    """Refused; ``code`` is a constant and at most a field name, never a path or content."""

    def __init__(self, code: str, codes=(), fields=()):
        super().__init__(code)
        self.code = code
        self.codes = list(codes) or [code]  # the rubric's blocking codes, when Save is refused
        self.fields = list(fields)


# ------------------------------------------------------------------ the bundle


@dataclass
class Bundle:
    root: Path | None  # None: built from bytes (``bundle_from_bytes``), not from a folder
    access: str
    bundle_id: str
    manifest: dict
    sequences: list[dict]
    items: dict[str, dict]  # item_id -> item, in file order
    families: list[str]
    posts: dict[str, dict] | None = None  # FULL only
    # The sequences file names the sets (a ``set`` key on any row): the local bundle, from its
    # folder or from its bytes. A publication's file names none. ``ordered`` applies the CHECK
    # allow-list to a bundle that carries sets, whatever built it.
    carries_sets: bool = False


def _lines(data: bytes, what: str) -> list[dict]:
    out = []
    for line in data.decode("utf-8").splitlines():
        if line.strip():
            try:
                raw = json.loads(line)
            except ValueError:
                raise AdjudicationError(f"NOT_JSON:{what}") from None
            if not isinstance(raw, dict):
                raise AdjudicationError(f"NOT_AN_OBJECT:{what}")
            out.append(raw)
    return out


def _read(root: Path, name: str) -> bytes:
    data = _read_private(root / name, f"adjudication bundle file {name}")
    if data is None:
        raise AdjudicationError(f"MISSING:{name}")
    return data


def _id(v, what: str, *, optional: bool = False) -> str | None:
    if v is None and optional:
        return None
    if not (isinstance(v, str) and _ID.match(v)):
        raise AdjudicationError(f"BAD_ID:{what}")
    return v


def _closed(v, allowed, what: str):
    if v is None:
        return None
    if v not in allowed:
        raise AdjudicationError(f"UNKNOWN_VALUE:{what}")
    return v


def _price(v, what: str) -> str:
    if v is None or v == "":
        return ""
    if isinstance(v, bool) or not isinstance(v, int | float | str):
        raise AdjudicationError(f"BAD_PRICE:{what}")
    try:
        d = Decimal(str(v))
    except InvalidOperation:
        raise AdjudicationError(f"BAD_PRICE:{what}") from None
    text = format(d.normalize(), "f")
    if not _PRICE.match(text):
        raise AdjudicationError(f"BAD_PRICE:{what}")
    return text


def _short(v, what: str, limit: int = MAX_TEXT) -> str:
    if v is None:
        return ""
    if not isinstance(v, str) or len(v) > limit or _CTRL.search(v):
        raise AdjudicationError(f"BAD_TEXT:{what}")
    return v


def _codes(values, what: str) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list) or not all(isinstance(c, str) and _CODE.match(c)
                                               for c in values):
        raise AdjudicationError(f"BAD_CODES:{what}")
    return list(values)


def _family(v, families, what: str = "family") -> str | None:
    if v is None:
        return None
    ok = v in FAMILY_EXTRA or v in families
    if not ok:
        raise AdjudicationError(f"UNKNOWN_VALUE:{what}")
    return v


def _ai(raw, families) -> dict:
    """The interpreter's reading, flattened to ``FIELDS`` ("" = not stated); unknown keys
    dropped, every closed value checked."""
    a = raw if isinstance(raw, dict) else {}
    entry, stop = a.get("entry") or {}, a.get("stop") or {}
    amend, pos = a.get("amendment") or {}, a.get("position_context") or {}
    if not all(isinstance(x, dict) for x in (entry, stop, amend, pos)) or not isinstance(
            a.get("targets") or [], list):
        raise AdjudicationError("BAD_SHAPE:ai")
    explicit = a.get("explicit")
    if explicit is not None and not isinstance(explicit, bool):
        raise AdjudicationError("UNKNOWN_VALUE:explicit")
    targets = [_price((t or {}).get("price") if isinstance(t, dict) else None, "targets")
               for t in a.get("targets") or []]
    return {
        "post_label": _closed(a.get("post_label"), POST_LABELS, "post_label") or "",
        "action": _closed(a.get("action"), ACTIONS, "action") or "",
        "family": _family(a.get("family"), families) or "",
        "instrument_as_read": _short(a.get("instrument_as_read"), "instrument_as_read"),
        "side": _closed(a.get("side"), SIDES, "side") or "",
        "effect": _closed(a.get("effect"), EFFECTS, "effect") or "",
        "timing": _closed(a.get("timing"), TIMINGS, "timing") or "",
        "explicit": "" if explicit is None else ("YES" if explicit else "NO"),
        "entry_price": _price(entry.get("price"), "entry.price"),
        "entry_role": _closed(entry.get("role"), ENTRY_ROLES, "entry.role") or "",
        "entry_exactness": _closed(entry.get("exactness"), EXACTNESS, "entry.exactness") or "",
        "stop_price": _price(stop.get("price"), "stop.price"),
        "targets": ", ".join(t for t in targets if t),
        "amendment_field": _closed(amend.get("field"), _Pattern(_CODE), "amendment.field") or "",
        "amendment_from": _short(_str(amend.get("from")), "amendment.from"),
        "amendment_to": _short(_str(amend.get("to")), "amendment.to"),
        "ambiguities": ", ".join(_codes(a.get("ambiguities"), "ambiguities")),
        "position_state": _closed(pos.get("state"), POSITION_STATES, "position_context.state")
        or "",
        "position_side": _closed(pos.get("side"), SIDES, "position_context.side") or "",
        "position_last_stop": _price(pos.get("last_stop"), "position_context.last_stop"),
        "idea_ref": _id(a.get("idea_ref"), "idea_ref", optional=True) or "",
    }


class _Pattern:
    """``in`` against a pattern, for ``_closed``."""

    def __init__(self, pattern):
        self.pattern = pattern

    def __contains__(self, v):
        return isinstance(v, str) and bool(self.pattern.match(v))


def _str(v):
    return None if v is None else str(v)


def _holds(raw) -> dict:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or not set(raw) <= set(HOLD_SCENARIOS):
        raise AdjudicationError("UNKNOWN_VALUE:holds")
    out = {}
    for k, v in raw.items():
        if not isinstance(v, dict):
            raise AdjudicationError("BAD_SHAPE:holds")
        out[k] = {"status": _closed(v.get("status"), HOLD_STATUSES, "holds.status") or "",
                  "reasons": _codes(v.get("reasons"), "holds.reasons")}
    return out


def _mapping(raw) -> dict:
    m = raw if isinstance(raw, dict) else {}
    approved = m.get("approved")
    if approved is not None and not isinstance(approved, bool):
        raise AdjudicationError("UNKNOWN_VALUE:mapping.approved")
    return {"reference_series": _short(m.get("reference_series"), "mapping.reference_series"),
            "proposed_execution_instrument": _short(m.get("proposed_execution_instrument"),
                                                    "mapping.proposed_execution_instrument"),
            "basis_treatment": _closed(m.get("basis_treatment"), _Pattern(_CODE),
                                       "mapping.basis_treatment") or "",
            "approved": approved}


def _item(raw: dict, sequences: dict, families) -> dict:
    kind = _closed(raw.get("kind"), KINDS, "kind")
    seq = _id(raw.get("sequence_id"), "sequence_id", optional=True)
    if kind is None or (seq is not None and seq not in sequences):
        raise AdjudicationError("UNKNOWN_VALUE:kind_or_sequence")
    refs = raw.get("context_refs") or []
    if not isinstance(refs, list):
        raise AdjudicationError("BAD_SHAPE:context_refs")

    def num(v, what):
        if v is not None and (isinstance(v, bool) or not isinstance(v, int) or v < 0):
            raise AdjudicationError(f"BAD_NUMBER:{what}")
        return v

    return {"item_id": _id(raw.get("item_id"), "item_id"), "kind": kind, "sequence_id": seq,
            "set": _closed(raw.get("set"), SETS, "set"),
            "post_ref": _id(raw.get("post_ref"), "post_ref"),
            "slot": num(raw.get("slot"), "slot"),
            "order_in_sequence": num(raw.get("order_in_sequence"), "order_in_sequence"),
            "context_refs": [_id(r, "context_refs") for r in refs],
            "ai": _ai(raw.get("ai"), families), "levels": _levels(raw.get("ai")),
            "holds": _holds(raw.get("holds")), "mapping": _mapping(raw.get("mapping"))}


def _levels(ai) -> list[dict]:
    """The interpreter's typed levels: ``{n, price, role, exactness, contract_month}``."""
    raw = (ai or {}).get("levels") if isinstance(ai, dict) else None
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(lv, dict) for lv in raw):
        raise AdjudicationError("BAD_SHAPE:levels")
    out = []
    for lv in raw:
        n = lv.get("n")
        if n is not None and (isinstance(n, bool) or not isinstance(n, int) or n < 0):
            raise AdjudicationError("BAD_NUMBER:levels.n")
        out.append({"n": n, "price": _price(lv.get("price"), "levels.price"),
                    "role": _closed(lv.get("role"), PRICE_ROLES, "levels.role") or "",
                    "exactness": _closed(lv.get("exactness"), EXACTNESS, "levels.exactness")
                    or "",
                    "contract_month": _closed(lv.get("contract_month"), CONTRACT_MONTHS,
                                              "levels.contract_month") or ""})
    return out


def _post(raw: dict) -> dict:
    media = raw.get("media") or []
    if not isinstance(media, list) or not all(isinstance(m, str) and _MEDIA.match(m)
                                              for m in media):
        raise AdjudicationError("BAD_MEDIA_NAME")
    text, published = raw.get("text"), raw.get("published_at")
    if not isinstance(text, str) or not isinstance(published, str):
        raise AdjudicationError("BAD_POST")
    try:
        datetime.fromisoformat(published)
    except ValueError:
        raise AdjudicationError("BAD_POST:published_at") from None
    numbers = raw.get("numbers") or []
    if not isinstance(numbers, list) or not all(
            isinstance(x, dict) and x.get("n") == k and isinstance(x.get("token"), str)
            and 0 < len(x["token"]) <= 32 and not _CTRL.search(x["token"])
            for k, x in enumerate(numbers)):
        raise AdjudicationError("BAD_NUMBERS")
    return {"post_ref": _id(raw.get("post_ref"), "post_ref"), "published_at": published,
            "text": text, "media": media, "revision": raw.get("revision"),
            "numbers": [x["token"] for x in numbers],
            "reply_to": _id(raw.get("reply_to"), "reply_to", optional=True),
            "quotes": _id(raw.get("quotes"), "quotes", optional=True)}


def bundle_digest(root: str | Path) -> str:
    """sha256 over one line per file other than ``manifest.json``, ordered by its POSIX path
    relative to the bundle (as strings): ``<path>\\0<sha256 hex of the bytes>\\n``. Reads
    every file (posts and media too): never called for a RESTRICTED session."""
    root = Path(root)
    names = []
    for folder, dirs, files in os.walk(root, followlinks=False):
        rel = Path(folder).relative_to(root)
        if any(n.startswith(".") for n in dirs) or any(
                f.startswith(".") and f != IGNORED_FILE for f in files):
            raise AdjudicationError("DOT_FILE_IN_BUNDLE")
        names += [(rel / f).as_posix() for f in files if f != IGNORED_FILE]
        dirs.sort()
    lines = []
    for name in sorted(n for n in names if n != "manifest.json"):
        data = _read_private(root / name, "bundle file")
        if data is None:
            raise AdjudicationError("BUNDLE_FILE_VANISHED")
        lines.append(f"{name}\0{hashlib.sha256(data).hexdigest()}\n")
    return hashlib.sha256("".join(lines).encode("utf-8")).hexdigest()


def check_folders(base: str | Path, *, media: bool) -> str | None:
    """Refuse a private folder (the base, ``bundle/``, ``versions/`` and, with ``media``,
    ``bundle/media/``) that others may read: mode 0700. Returns the synced-folder class (a
    constant) when the base lies in a cloud-synced folder, else None."""
    base = Path(base).expanduser()
    folders = [base, base / "bundle", base / "versions"] + ([base / "bundle" / "media"]
                                                            if media else [])
    for folder in folders:
        try:
            st_ = os.stat(folder, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(st_.st_mode) or stat.S_IMODE(st_.st_mode) & 0o077:
            raise AdjudicationError("PRIVATE_FOLDER_NOT_0700")
    return synced_folder_class(base / "annotations.jsonl")


def _manifest(data: bytes) -> dict:
    try:
        manifest = json.loads(data)
    except ValueError:
        raise AdjudicationError("NOT_JSON:manifest") from None
    if not isinstance(manifest, dict) or manifest.get("schema") != BUNDLE_SCHEMA:
        raise AdjudicationError("BUNDLE_SCHEMA")
    bundle_id = manifest.get("bundle_id")
    if not (isinstance(bundle_id, str) and re.fullmatch(r"[0-9a-f]{64}", bundle_id)):
        raise AdjudicationError("BAD_BUNDLE_ID")
    return manifest


def bundle_from_bytes(manifest: bytes, sequences: bytes, items: bytes, posts: bytes | None, *,
                      access: str) -> Bundle:
    """The bundle of the four files' bytes, validated: everything ``load_bundle`` checks but the
    private-path guards and the ``bundle_id`` digest, which belong to the folder (``root`` is
    None). RESTRICTED never looks at ``posts``."""
    if access not in (FULL, RESTRICTED):
        raise AdjudicationError("UNKNOWN_ACCESS")
    manifest = _manifest(manifest)
    families = manifest.get("families")
    if not (isinstance(families, list) and all(isinstance(f, str) and _FAMILY_RE.match(f)
                                               for f in families)):
        raise AdjudicationError("UNKNOWN_VALUE:families")
    families = [f for f in dict.fromkeys(families) if f not in FAMILY_EXTRA]
    by_id = {}
    carries_sets = False
    for raw in _lines(sequences, "sequences"):
        carries_sets = carries_sets or "set" in raw
        sid = _id(raw.get("sequence_id"), "sequence_id")
        refs, order = raw.get("post_refs"), raw.get("review_order")
        if sid in by_id or not isinstance(refs, list) or isinstance(order, bool) \
                or not isinstance(order, int):
            raise AdjudicationError("BAD_SEQUENCE")
        by_id[sid] = {"sequence_id": sid, "set": _closed(raw.get("set"), SETS, "set"),
                      "post_refs": [_id(r, "post_refs") for r in refs],
                      "review_order": order}
    if sorted(s["review_order"] for s in by_id.values()) != list(range(1, len(by_id) + 1)):
        raise AdjudicationError("BAD_REVIEW_ORDER")
    found: dict[str, dict] = {}
    for raw in _lines(items, "items"):
        item = _item(raw, by_id, families)
        if item["item_id"] in found:
            raise AdjudicationError("DUPLICATE_ITEM")
        found[item["item_id"]] = item
    bundle = Bundle(None, access, manifest["bundle_id"], manifest,
                    sorted(by_id.values(), key=lambda s: s["review_order"]), found,
                    families + list(FAMILY_EXTRA), carries_sets=carries_sets)
    if access == FULL:
        if posts is None:
            raise AdjudicationError("MISSING:posts.jsonl")
        by_ref = {}
        for raw in _lines(posts, "posts"):
            p = _post(raw)
            by_ref[p["post_ref"]] = p
        wanted = {r for s in by_id.values() for r in s["post_refs"]} | {
            r for i in found.values() for r in [i["post_ref"], *i["context_refs"]]} | {
            p[k] for p in by_ref.values() for k in ("reply_to", "quotes") if p[k]}
        if not wanted <= set(by_ref):
            raise AdjudicationError("UNKNOWN_POST_REF")
        if any(lv["n"] is not None and lv["n"] >= len(by_ref[i["post_ref"]]["numbers"])
               for i in found.values() for lv in i["levels"]):
            raise AdjudicationError("LEVEL_NOT_IN_NUMBERS")
        bundle.posts = by_ref
    else:
        allowed = set(families) | set(INSTRUMENT_WORDS)

        def shown(v: str) -> bool:
            return bool(_NUMBER.match(v)) or v in allowed

        for item in found.values():
            withheld = [f for f in FREE_TEXT_FIELDS if item["ai"][f] and not shown(item["ai"][f])]
            withheld += [f"mapping.{f}" for f in FREE_TEXT_MAPPING
                         if item["mapping"][f] and not shown(item["mapping"][f])]
            for f in withheld:
                if f.startswith("mapping."):
                    item["mapping"][f.removeprefix("mapping.")] = ""
                else:
                    item["ai"][f] = ""
            item["withheld"] = withheld
    return bundle


def load_bundle(path: str | Path, access: str) -> Bundle:
    """The bundle, validated. RESTRICTED reads ``manifest.json``, ``sequences.jsonl`` and
    ``items.jsonl`` only: ``posts.jsonl`` and ``media/`` are never opened."""
    if access not in (FULL, RESTRICTED):
        raise AdjudicationError("UNKNOWN_ACCESS")
    root = check_private_path(Path(path).expanduser() / "manifest.json", "bundle").parent
    manifest = _read(root, "manifest.json")
    bundle_id = _manifest(manifest)["bundle_id"]  # the manifest's own faults first, as ever
    if access == FULL and bundle_digest(root) != bundle_id:
        raise AdjudicationError("BUNDLE_ID_MISMATCH")
    bundle = bundle_from_bytes(
        manifest, _read(root, "sequences.jsonl"), _read(root, "items.jsonl"),
        _read(root, "posts.jsonl") if access == FULL else None, access=access)
    bundle.root = root
    return bundle


def read_media(bundle: Bundle, post_ref: str, name: str) -> bytes:
    """One image of a post, by a name the post lists, from ``media/`` only; FULL only."""
    if bundle.access != FULL or bundle.posts is None:
        raise AdjudicationError("RESTRICTED")
    post = bundle.posts.get(post_ref)
    if post is None or name not in post["media"] or not _MEDIA.match(name):
        raise AdjudicationError("MEDIA_NOT_LISTED")
    with PrivateDir(bundle.root / "media" / name, "bundle image") as d:
        fd = d.open(d.name, os.O_RDONLY)
        with os.fdopen(fd, "rb") as f:
            if os.fstat(f.fileno()).st_size > MAX_MEDIA_BYTES:
                raise AdjudicationError("MEDIA_TOO_LARGE")
            data = f.read(MAX_MEDIA_BYTES + 1)
    if len(data) > MAX_MEDIA_BYTES:
        raise AdjudicationError("MEDIA_TOO_LARGE")
    if not (data.startswith(_MAGIC) or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")):
        raise AdjudicationError("MEDIA_NOT_AN_IMAGE")
    return data


@dataclass(frozen=True)
class Scope:
    """The sequences offered: the first ``first`` in review order and, beyond them, the ``listed``
    ones (the reviewers file's ``additional_sequences``), all in review order. A listed id inside
    the first ``first`` is offered once, where the prefix offers it. Only ever built by
    ``scope_of`` with at least one listed id: a scope without a list stays the plain ``int``."""

    first: int
    listed: tuple[str, ...]

    def __str__(self) -> str:
        return f"{self.first} and {len(self.listed)} listed"


def scope_of(first: int, listed=()) -> int | Scope:
    """The scope of a reviewers file or of a hosted reviewer row: the plain prefix count when
    nothing is listed (every reader then sees exactly what it saw before the list existed), else
    a ``Scope``."""
    return Scope(first, tuple(listed)) if listed else first


def scope_parts(scope: int | Scope | None) -> tuple[int | None, tuple[str, ...]]:
    """(the prefix count, the listed ids) of a scope; (None, ()) for no scope (everything)."""
    return (scope.first, scope.listed) if isinstance(scope, Scope) else (scope, ())


def scope_text(scope: int | Scope | None) -> str:
    """A scope in the words the operator tools print: "20", or "20 and 27 listed"."""
    return "all" if scope is None else str(scope)


def ordered(bundle: Bundle, scope: int | Scope | None = None
            ) -> list[tuple[str | None, list[dict]]]:
    """Items by sequence in ``review_order`` (a balanced round-robin: any prefix is a balanced
    sample), each sequence's label-only items with it, then the items of no sequence (the
    sampled label-only posts). Within a sequence: in time order (the post's place in the
    sequence's time-ordered ``post_refs``), then slot, then order. With ``scope``: only the
    first ``scope`` sequences (a ``Scope``: and its listed ones, in review order), and the items
    of no sequence only once the scope covers all. A listed id that is no sequence of the bundle
    refuses (LISTED_SEQUENCE_UNKNOWN). The owner's rule (4 December 2026): only CHECK sequences
    may be listed. A listed DESIGN sequence refuses wherever a bundle carries it
    (LISTED_SEQUENCE_IS_DESIGN); a bundle that carries sets (``carries_sets``: the local one,
    from its folder or its bytes) or that was loaded from a folder (``root``: always the local
    one, even when its sequences file names no set) refuses any other listed set too, "no set"
    included (LISTED_SEQUENCE_NOT_CHECK). A publication carries no set: its reader (the site) cannot
    check, and the operator tool refuses before it publishes. The prefix's own sequences are
    never checked."""
    out = []
    first, listed = scope_parts(scope)
    if listed and not set(listed) <= {s["sequence_id"] for s in bundle.sequences}:
        raise AdjudicationError("LISTED_SEQUENCE_UNKNOWN")
    wanted = set(listed)
    sets = [s.get("set") for s in bundle.sequences if s["sequence_id"] in wanted]
    if "DESIGN" in sets:
        raise AdjudicationError("LISTED_SEQUENCE_IS_DESIGN")
    if (bundle.carries_sets or bundle.root is not None) and any(x != "CHECK" for x in sets):
        raise AdjudicationError("LISTED_SEQUENCE_NOT_CHECK")
    shown = bundle.sequences if scope is None else [
        s for k, s in enumerate(bundle.sequences) if k < first or s["sequence_id"] in wanted]
    for s in shown:  # already in review_order
        refs = s["post_refs"]
        mine = [i for i in bundle.items.values() if i["sequence_id"] == s["sequence_id"]]
        mine.sort(key=lambda i: (refs.index(i["post_ref"]) if i["post_ref"] in refs else 1e9,
                                 i["slot"] or 0, i["order_in_sequence"] or 0))
        out.append((s["sequence_id"], mine))
    rest = [i for i in bundle.items.values() if i["sequence_id"] is None]
    if len(shown) < len(bundle.sequences):
        rest = []
    return out + ([(None, rest)] if rest else [])


# ------------------------------------------------------------------ the system's reading


def system_reading(bundle: Bundle, item: dict) -> dict:
    """The ``ai`` block as a flat reading (the idea association derived from ``idea_ref``).
    Shown beside the reviewer's fields after the reveal; never used to fill one of them."""
    ai = dict(item["ai"])
    ref, seq = ai.pop("idea_ref"), item["sequence_id"]
    sequences = {s["sequence_id"] for s in bundle.sequences}
    target = bundle.items[ref]["sequence_id"] if ref in bundle.items else (
        ref if ref in sequences else None)
    if not ref:
        idea = "NEW_IDEA"
    elif target is not None and target == seq:
        idea = "SAME_AS_PREVIOUS"
    elif target is not None:
        idea = f"SEQUENCE:{target}"
    else:
        idea = "UNKNOWN"
    out = {**ai, "idea": idea}
    keys = SYSTEM_LABEL_ONLY if item["kind"] == "LABEL_ONLY" else SYSTEM_FIELDS
    return {f: out[f] for f in keys}


def post_forms(bundle: Bundle, item: dict) -> list[dict]:
    """The INSTRUCTION items of the bundle that share ``item``'s post, in slot order: its forms
    (rubric section 1). A label-only item is a form of its own."""
    if item["kind"] != "INSTRUCTION":
        return [item]
    order = list(bundle.items)
    forms = [i for i in bundle.items.values()
             if i["post_ref"] == item["post_ref"] and i["kind"] == "INSTRUCTION"]
    return sorted(forms, key=lambda i: (i["slot"] or 0, i["order_in_sequence"] or 0,
                                        order.index(i["item_id"])))


def post_siblings(bundle: Bundle, item: dict, scope: int | None) -> list[str]:
    """Every item of ``item``'s post within the scope (blind-first holds per POST)."""
    scoped = {i["item_id"] for _, items in ordered(bundle, scope) for i in items}
    return [i for i, x in bundle.items.items() if x["post_ref"] == item["post_ref"]
            and (i in scoped or i == item["item_id"])]


def form_context(bundle: Bundle, item: dict, *, revealed: bool, rows=None,
                 earlier_positions=()) -> R.FormContext:
    """The rubric's context for ``item``: its form number among the post's forms, the reveal,
    the system's mapping block, the price table's rows (by default this session's rows; the
    freeze passes the reading's own) and the reviewer's earlier actions of the post."""
    forms = post_forms(bundle, item)
    k = next(n for n, i in enumerate(forms, 1) if i["item_id"] == item["item_id"])
    m = item["mapping"]
    return R.FormContext(
        kind=item["kind"], form_index=k, forms_in_post=len(forms), revealed=revealed,
        mapping=(bool(m.get("reference_series")), bool(m.get("proposed_execution_instrument"))),
        rows=tuple(k for k, _ in table_rows(bundle, item)) if rows is None else tuple(rows),
        earlier_positions=tuple(earlier_positions))


def latest_own_reading(records: list[dict], item_id: str, bundle: Bundle, login: str):
    """This login's latest rubric-2 reading of the item (AFTER_REVEAL first, else INDEPENDENT)."""
    for phase in (AFTER_REVEAL, INDEPENDENT):
        found = [r for r in _of(records, item_id, bundle.bundle_id, phase, login)
                 if r.get("rubric") == RUBRIC]
        if found:
            return found[-1]
    return None


def earlier_positions(records: list[dict], bundle: Bundle, item: dict, login: str) -> list:
    """``(family, position_after)`` of this login's saved readings of the earlier forms of the
    post, in form order (section 13.1)."""
    out = []
    for f in post_forms(bundle, item):
        if f["item_id"] == item["item_id"]:
            break
        rec = latest_own_reading(records, f["item_id"], bundle, login)
        if rec is not None:
            out.append((rec["reading"].get("family", ""), R.position_after(rec["reading"])))
    return out


def position_compared(bundle: Bundle, item: dict, reading: dict) -> bool:
    """False on a form whose post has an earlier form in the same market (the reviewer's market
    or the system's): the system's position block is shown there but not compared (13.1)."""
    mine = {reading.get("family", ""), item["ai"].get("family", "")} - {"", R.NOT_APPLICABLE}
    for f in post_forms(bundle, item):
        if f["item_id"] == item["item_id"]:
            return True
        if f["ai"].get("family") in mine:
            return False
    return True


def compared_fields(bundle: Bundle, item: dict, reading: dict, earlier=()) -> tuple[str, ...]:
    pos = position_compared(bundle, item, reading) and not any(
        fam and fam == reading.get("family") for fam, _ in earlier)
    return R.compared_fields(item["kind"], position_compared=pos)


def prefill_verdicts(reading: dict, system: dict, kind: str, fields=None) -> dict[str, str]:
    """Per compared field, a verdict on the SYSTEM's value pre-filled from the comparison
    (section 8): NOT_APPLICABLE when the field does not apply to the reviewer's reading."""
    return {f: R.prefill_verdict(f, reading.get(f, ""), system.get(f, ""))
            for f in (R.compared_fields(kind) if fields is None else fields)}


def table_rows(bundle: Bundle, item: dict) -> list[tuple[str, str]]:
    """The price table's rows (key, label). FULL: one per number of the post's ``numbers``,
    labelled with its token (source-derived, no role). RESTRICTED (no text): one per typed level
    of the system's reading, labelled with its price. LABEL_ONLY items have no table."""
    if item["kind"] == "LABEL_ONLY":
        return []
    if bundle.posts is not None:
        return [(f"n:{k}", t) for k, t in enumerate(bundle.posts[item["post_ref"]]["numbers"])]
    return [(f"level:{k}", lv["price"] or "-") for k, lv in enumerate(item["levels"])]


CONTEXT_WORDS = 4


def table_row_details(bundle: Bundle, item: dict) -> list[dict]:
    """Per row: ``key``, ``label`` (the number as written), ``k`` and ``m`` (its occurrence
    among equal numbers of the table) and, FULL only, ``context``: a few words either side of
    THAT occurrence in the post text (publisher text: plain-text rendering only)."""
    rows = table_rows(bundle, item)
    seen: dict[str, int] = {}
    counts: dict[str, int] = {}
    for _, label in rows:
        counts[R.norm_price(label)] = counts.get(R.norm_price(label), 0) + 1
    text = bundle.posts[item["post_ref"]]["text"] if bundle.posts is not None else None
    pos, out = 0, []
    for key, label in rows:
        n = R.norm_price(label)
        seen[n] = seen.get(n, 0) + 1
        context = None
        if text is not None:
            hit = re.search(r"(?<![\d.,])" + re.escape(label) + r"(?![\d])", text[pos:])
            if hit:
                start, end = pos + hit.start(), pos + hit.end()
                before = text[:start].split()[-CONTEXT_WORDS:]
                after = text[end:].split()[:CONTEXT_WORDS]
                mark = f"[{label}]"
                if after and text[end:end + 1] and not text[end].isspace():
                    mark, after = mark + after[0], after[1:]  # "[70]." stays together
                context = clean_text(" ".join([*before, mark, *after]))
                pos = end
        out.append({"key": key, "label": label, "k": seen[n], "m": counts[n],
                    "context": context})
    return out


def system_rows(bundle: Bundle, item: dict) -> dict[str, dict]:
    """The system's answer per table row. A number the interpreter typed no level for was NOT
    READ by it: ``{"not_read": True}``, never a claim that it is not a price."""
    out = {}
    for key, _label in table_rows(bundle, item):
        kind, k = key.split(":")
        if kind == "level":
            lv = item["levels"][int(k)]
        else:
            lv = next((x for x in item["levels"] if x["n"] == int(k)), None)
        out[key] = ({f: lv[f] for f in LEVEL_KEYS} if lv else
                    {"role": "", "exactness": "", "contract_month": "", "not_read": True})
    return out


def prefill_row_verdicts(levels: list[dict], system: dict[str, dict]) -> dict[str, str]:
    """Per row: NOT_APPLICABLE when the table does not apply to the reviewer's reading; NOT_READ
    when the system read no level there (no verdict on a claim it never made); else CONFIRM when
    role, exactness and contract month equal the system's (two NOT_A_PRICE rows agree whatever
    else), else CORRECT; an unanswered row is UNSURE."""
    return {row["row"]: R.prefill_row_verdict(row, system.get(row["row"], {})) for row in levels}


_THOUSANDS = re.compile(r"^\d{1,3}(,\d{3})+(\.\d+)?$")


def _reviewer_price(v: str, f: str) -> str:
    return _price(v.replace(",", "") if _THOUSANDS.match(v) else v, f)


def _clean_levels(rows, bundle: Bundle, item: dict, partial: bool) -> list[dict]:
    keys = [k for k, _ in table_rows(bundle, item)]
    if not isinstance(rows, list) or not all(isinstance(r, dict) and set(r) <= {
            "row", *R.ROW_KEYS} and r.get("row") in keys for r in rows):
        raise AdjudicationError("BAD_VALUE:levels")
    given = {r["row"]: r for r in rows}
    out = []
    allowed = {"role": (*R.TABLE_ROLES, R.NOT_APPLICABLE),
               "exactness": (*R.ROW_EXACTNESS, R.NOT_APPLICABLE),
               "contract_month": (*R.ROW_MONTHS, R.NOT_APPLICABLE)}
    for k in keys:
        if partial and k not in given:
            continue
        r = given.get(k, {})
        if not all(isinstance(r.get(c, ""), str) for c in R.ROW_KEYS):
            raise AdjudicationError("BAD_VALUE:levels")
        row = {"row": k, **{c: str(r.get(c) or "") for c in R.ROW_KEYS}}
        for c, values in allowed.items():
            if row[c] and row[c] not in values:
                raise AdjudicationError(f"UNKNOWN_VALUE:levels.{c}")
        row["month_named"] = R.clean_month(row["month_named"])
        if row["month_named"] and not re.fullmatch(r"[A-Z0-9]{1,12}", row["month_named"]):
            raise AdjudicationError("BAD_VALUE:levels.month_named")
        out.append(row)
    return out


def _clean_extras(v, bundle: Bundle) -> list[dict]:
    if not isinstance(v, list) or len(v) > R.MAX_ADDITIONAL:
        raise AdjudicationError("BAD_VALUE:additional_actions")
    allowed = {"timing": R.ADDITIONAL_TIMINGS, "action": R.ADDITIONAL_ACTIONS,
               "family": tuple(bundle.families), "side": R.SIDES}
    out = []
    for x in v:
        if not isinstance(x, dict) or not set(x) <= set(R.ADDITIONAL_KEYS) or not all(
                isinstance(x.get(k, ""), str) for k in R.ADDITIONAL_KEYS):
            raise AdjudicationError("BAD_VALUE:additional_actions")
        rec = {k: x.get(k, "").strip() for k in R.ADDITIONAL_KEYS}
        if any(rec[k] and rec[k] not in allowed[k] for k in R.ADDITIONAL_KEYS):
            raise AdjudicationError("UNKNOWN_VALUE:additional_actions")
        out.append(rec)
    return out


def clean_reading(reading: dict, item: dict, bundle: Bundle, *, partial: bool = False) -> dict:
    """A reviewer's rubric-2 values checked against the closed sets and shapes ("" =
    unanswered). Whether they fit together is the rubric's ``validate``."""
    allowed = R.fields_for(item["kind"])
    table = item["kind"] != "LABEL_ONLY"
    if not isinstance(reading, dict) or not set(reading) <= set(allowed) | (
            {LEVELS} if table else set()):
        raise AdjudicationError("UNKNOWN_FIELD")
    sequences = [s["sequence_id"] for s in bundle.sequences]
    out = {}
    if table and (LEVELS in reading or not partial):
        out[LEVELS] = _clean_levels(reading.get(LEVELS, []), bundle, item, partial)
    for f in (reading if partial else allowed):
        if f == LEVELS:
            continue
        v = reading.get(f, [] if f in R.LIST_FIELDS else "")
        if f == "ambiguities":
            if not isinstance(v, list) or not all(isinstance(c, str) and c in R.AMBIGUITIES
                                                  for c in v):
                raise AdjudicationError("UNKNOWN_VALUE:ambiguities")
            out[f] = list(dict.fromkeys(v))
            continue
        if f == "additional_actions":
            out[f] = _clean_extras(v, bundle)
            continue
        if not isinstance(v, str) or _CTRL.search(v) or len(v) > MAX_TEXT:
            raise AdjudicationError(f"BAD_VALUE:{f}")
        v = v.strip()
        if f in R.PRICE_FIELDS and v and v not in R.VALUE_SENTINELS[f] + (R.NOT_APPLICABLE,):
            v = _reviewer_price(v, f)
        elif f == "targets" and v and v not in R.VALUE_SENTINELS[f] + (R.NOT_APPLICABLE,):
            v = ", ".join(_price(x.strip(), f) for x in v.split(",") if x.strip())
        elif f in ("amendment_to", "amendment_from") and R.is_price(v.replace(",", "")):
            v = _reviewer_price(v, f)
        problem = R.value_problem(f, v, bundle.families, sequences)
        if problem:
            raise AdjudicationError(problem)
        out[f] = v
    return out


def reset_by_amendment(reading: dict, merged: dict, amended: dict,
                       ctx: R.FormContext) -> set[str]:
    """14.3: the fields the approver did not amend whose state (asked, derived, not applicable,
    pending) differs between the source reading and ``merged``, or that were derived in the
    source and are asked in ``merged``: they are reset to unanswered. 15.2: amending ``action``,
    ``timing`` or ``announcement`` also resets ``effect`` when it is asked in ``merged`` and was
    not amended."""
    src = R.applicability(R.complete(reading, ctx), ctx)
    now = R.applicability(merged, ctx)
    out = {f for f, s in now.items() if f != LEVELS and f not in amended and (
        f not in src or src[f].state != s.state)}
    if {"action", "timing", "announcement"} & set(amended) and "effect" not in amended and \
            now.get("effect", R.Status(R.NA)).state == R.ASK:
        out.add("effect")
    return out


def amendment_required(reading: dict, merged: dict, amended: dict,
                       ctx: R.FormContext) -> set[str]:
    """15.2: the fields the approver must answer even when the reviewer's record is escalated:
    those the amendment reset, and those the approver blanked (a field answered in the source
    that the amendment sets to unanswered)."""
    blanked = {f for f, v in amended.items() if f != LEVELS and v in ("", [])
               and reading.get(f) not in ("", [], None)}
    return reset_by_amendment(reading, merged, amended, ctx) | blanked


def merge_amendment(reading: dict, amended: dict, ctx: R.FormContext | None = None) -> dict:
    """The reviewed reading with the approver's amended fields; price-table rows by row. With
    ``ctx`` (rubric 2): every field the approver did not amend that is derived or does not apply
    in the merged reading is derived again (so an amended action re-derives what follows), and
    every such field whose state changes through the amendment, or that was derived and is now
    asked, is reset to unanswered (14.3: REQUIRED_UNANSWERED until the approver answers it)."""
    out = {**reading, **{k: v for k, v in amended.items() if k != LEVELS}}
    rows = {r["row"]: dict(r) for r in reading.get(LEVELS, [])}
    rows.update({r["row"]: {**rows.get(r["row"], {}), **r} for r in amended.get(LEVELS, [])})
    if rows or LEVELS in reading:
        out[LEVELS] = list(rows.values())
    if ctx is None:
        return out
    for _ in range(8):
        before = repr(out)
        st = R.applicability(out, ctx)
        changed = reset_by_amendment(reading, out, amended, ctx)
        for f, s in st.items():
            if f != LEVELS and f not in amended and (
                    s.state in (R.DERIVED, R.NA, R.PENDING) or f in changed):
                out[f] = [] if f in R.LIST_FIELDS else ""
        if st.get(LEVELS, R.Status(R.NA)).state != R.ASK and LEVELS not in amended:
            out[LEVELS] = [{"row": r["row"]} for r in out.get(LEVELS, [])]
        out = R.complete(out, ctx)
        if repr(out) == before:
            break
    return out


# ------------------------------------------------------------------ reviewers and sessions


@dataclass(frozen=True)
class Reviewer:
    login: str
    name: str
    role: str
    access: str


@dataclass
class Reviewers:
    entries: dict[str, Reviewer]  # casefolded login -> entry
    remote_full_context_authorized: bool = False
    scope_sequences: int = DEFAULT_SCOPE
    additional_sequences: tuple[str, ...] = ()  # sequences offered beyond the first N

    @property
    def scope(self) -> int | Scope:
        """The scope a session of this file is offered (``scope_of``)."""
        return scope_of(self.scope_sequences, self.additional_sequences)


def load_reviewers(path: str | Path) -> Reviewers:
    """The owner-edited reviewers file (TOML, mode 0600)::

        remote_full_context_authorized = false
        [[reviewer]]
        login = "reviewer@example.com"
        name = "Reviewer Example"
        role = "REVIEWER"   # or APPROVER
        access = "FULL"     # or RESTRICTED

    plus ``scope_sequences = 20`` (default): only the first that many sequences in review order
    are offered (the sampled label-only posts once it covers all); and, optionally,
    ``additional_sequences = ["<sequence id>", ...]``: at most 100 distinct sequence ids offered
    as well, beyond that prefix, in review order (absent or empty: none; an id inside the prefix
    is offered once). The line goes at the top of the file, above the first ``[[reviewer]]``:
    below it TOML makes it a key of that entry, which is refused (REVIEWERS_FILE_ENTRY), never
    ignored. An id that is not a sequence of the bundle refuses wherever the bundle is read with
    this scope (LISTED_SEQUENCE_UNKNOWN).
    """
    data = _read_private(path, "reviewers file")
    if data is None:
        raise AdjudicationError("NO_REVIEWERS_FILE")
    try:
        raw = tomllib.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise AdjudicationError("REVIEWERS_FILE_UNREADABLE") from None
    switch = raw.get("remote_full_context_authorized", False)
    scope = raw.get("scope_sequences", DEFAULT_SCOPE)
    if not isinstance(switch, bool) or not set(raw) <= {
            "remote_full_context_authorized", "reviewer", "scope_sequences",
            "additional_sequences"} or isinstance(
            scope, bool) or not isinstance(scope, int) or scope < 1:
        raise AdjudicationError("REVIEWERS_FILE_UNREADABLE")
    listed = listed_sequences(raw.get("additional_sequences", []))
    entries = {}
    for r in raw.get("reviewer") or []:
        login, name = r.get("login"), r.get("name", "")
        if "additional_sequences" in r:  # written below a [[reviewer]]: refused, never ignored
            raise AdjudicationError("REVIEWERS_FILE_ENTRY")
        if not (isinstance(login, str) and login.strip() and isinstance(name, str)) \
                or r.get("role") not in (REVIEWER, APPROVER) \
                or r.get("access") not in (FULL, RESTRICTED) or login.casefold() in entries:
            raise AdjudicationError("REVIEWERS_FILE_ENTRY")
        entries[login.casefold()] = Reviewer(login, name, r["role"], r["access"])
    return Reviewers(entries, switch, scope, listed)


LIST_KEY = "additional_sequences"


def list_text(ids) -> bytes:
    """A list's CANONICAL form: the reviewers file's key, one id per line, in the list's order;
    the bytes ``eval_tools/untouched_check_ids.py`` writes as ``untouched_check_sequences.toml``,
    so ``list_sha256`` of its ids is that file's sha256."""
    return (f"{LIST_KEY} = [\n" + "".join(f'    "{s}",\n' for s in ids) + "]\n").encode("ascii")


def list_sha256(ids) -> str:
    """The sha256 of ``list_text``: what ``--expect-list-sha256`` compares (the exact frozen list,
    its order included)."""
    return hashlib.sha256(list_text(ids)).hexdigest()


def listed_by_set(bundle: Bundle, scope: int | Scope | None) -> tuple[int, int, int, int]:
    """(CHECK, DESIGN, of no set: the listed ids by the bundle's ``set``; the listed ids inside the
    first N) of a scope. An id that is no sequence of the bundle is not counted (``ordered``
    refuses it). Reads the sequences only and never refuses: it is printed before a refusal."""
    first, listed = scope_parts(scope)
    place = {s["sequence_id"]: (n, s.get("set")) for n, s in enumerate(bundle.sequences, 1)}
    known = [place[s] for s in listed if s in place]
    sets = [st for _n, st in known]
    return (sets.count("CHECK"), sets.count("DESIGN"),
            len(sets) - sets.count("CHECK") - sets.count("DESIGN"),
            sum(first is not None and n <= first for n, _st in known))


def listed_sequences(raw) -> tuple[str, ...]:
    """The value of ``additional_sequences`` (the reviewers file's, or a file of that one line):
    a list of at most 100 distinct ids of the bundle's id shape; else REVIEWERS_FILE_UNREADABLE."""
    if not isinstance(raw, list) or len(raw) > MAX_ADDITIONAL_SEQUENCES or not all(
            isinstance(i, str) and _ID.fullmatch(i) for i in raw) or len(set(raw)) != len(raw):
        raise AdjudicationError("REVIEWERS_FILE_UNREADABLE")
    return tuple(raw)


@dataclass(frozen=True)
class Session:
    login: str
    name: str
    role: str
    access: str  # the EFFECTIVE access of this session
    via_proxy: bool
    # Sequences offered (reviewers file): the first N, or a ``Scope`` with listed ones (``scope_of``);
    # None: all (tools, tests).
    scope: int | Scope | None = None


def resolve_session(headers, env, reviewers: Reviewers, port: int) -> Session:
    """Who this session is and what it may see, by the configured mode
    (``vocab_recommend.request_identity``). PUBLISHED: the proxy's login, and the session is
    proxied by configuration: RESTRICTED whatever the entry says while
    ``remote_full_context_authorized`` is false. LOCAL: ``TRADINGBOT_REVIEW_LOCAL_IDENTITY``; any
    proxy header refuses the request. Not listed, or anything else: refused."""
    ident = request_identity(headers, {k: v for k, v in env.items()
                                       if not k.endswith("ALLOWED_LOGINS")}, port)
    if ident.refused:
        raise AdjudicationError(ident.refused)
    entry = reviewers.entries.get(ident.login.casefold()) if ident.login else None
    if entry is None:
        raise AdjudicationError("NOT_LISTED")
    access = entry.access if (not ident.via_proxy or reviewers.remote_full_context_authorized) \
        else RESTRICTED
    return Session(entry.login, entry.name, entry.role, access, ident.via_proxy,
                   reviewers.scope)


# ------------------------------------------------------------------ the annotation log


def annotations_path(base: str | Path) -> Path:
    return Path(base).expanduser() / "annotations.jsonl"


def read_annotations(base: str | Path) -> Verification:
    v = verify_log(annotations_path(base), ANNOTATION_SCHEMA, "annotation log")
    return v if v is not None else Verification(True)


def _of(records, item_id, bundle_id, phase=None, login=None):
    return [r for r in records if r.get("item_id") == item_id and r.get("bundle_id") == bundle_id
            and (phase is None or r.get("phase") == phase)
            and (login is None or (r.get("annotator") or {}).get("login") == login)]


def rubric2(records: list[dict]) -> list[dict]:
    """The records of rubric 2 (a record without ``rubric`` is rubric 1: never edited, still
    verified, not an adjudication under rubric 2)."""
    return [r for r in records if r.get("rubric") == RUBRIC]


def check_reading(bundle: Bundle, item: dict, reading: dict, *, revealed: bool,
                  records: list[dict], login: str, flags=(), confidence: str = "",
                  notes: str = "", rows=None) -> tuple[dict, R.Checks, R.FormContext]:
    """The rubric's checks of a (cleaned) reading, as Save runs them: the completed reading,
    the blocking codes and warnings, and the context used (the app shows the same)."""
    ctx = form_context(bundle, item, revealed=revealed, rows=rows,
                       earlier_positions=earlier_positions(records, bundle, item, login))
    done = R.complete(reading, ctx)
    return done, R.validate(done, ctx, flags=flags, confidence=confidence, notes=notes), ctx


def _enforce(checks: R.Checks, acknowledged: list[str]) -> None:
    if checks.blocking:
        raise AdjudicationError("BLOCKED:" + ",".join(checks.codes), checks.codes,
                                [f for _, f in checks.blocking])
    if set(checks.warnings) != set(acknowledged):
        raise AdjudicationError("WARNINGS_NOT_ACKNOWLEDGED")


def _check_verdicts(bundle: Bundle, item: dict, done: dict, verdicts: dict, ctx) -> None:
    compared = set(compared_fields(bundle, item, done, ctx.earlier_positions))
    withheld = set(item.get("withheld", ()))  # a withheld field: no verdict due
    flat = {f: v for f, v in verdicts.items() if f != LEVELS}
    ok = set(flat) <= compared and compared - withheld <= set(flat) and all(
        (v == R.VERDICT_NOT_APPLICABLE) if done.get(f) == R.NOT_APPLICABLE else v in VERDICTS
        for f, v in flat.items())
    rows, sys_rows = done.get(LEVELS, []), system_rows(bundle, item)
    if rows:
        given = verdicts.get(LEVELS)
        ok = ok and isinstance(given, dict) and set(given) == {r["row"] for r in rows} and all(
            given[r["row"]] == want if (want := R.expected_row_verdict(
                r, sys_rows.get(r["row"], {}))) else given[r["row"]] in VERDICTS for r in rows)
    elif LEVELS in verdicts:
        ok = False
    if not ok:
        raise AdjudicationError("VERDICT_FOR_EVERY_COMPARED_FIELD")


def _annotation(bundle: Bundle, session: Session, item_id: str, phase: str, blind: bool,
                reading: dict, field_verdicts: dict | None, flags, confidence: str, notes: str,
                refers_to: int | None, outcome: str | None, acknowledged_warnings,
                now: datetime | None):
    """The checks of an annotation that need no record; returns ``make(records) -> record``,
    which runs the checks against the records already stored and builds the record (without
    ``schema``, ``seq``, ``prev_sha256``)."""
    item = bundle.items.get(item_id)
    if item is None:
        raise AdjudicationError("UNKNOWN_ITEM")
    if session.scope is not None and item_id not in {
            i["item_id"] for _, items in ordered(bundle, session.scope) for i in items}:
        raise AdjudicationError("OUTSIDE_SCOPE")
    if phase not in (INDEPENDENT, AFTER_REVEAL, APPROVAL):
        raise AdjudicationError("UNKNOWN_PHASE")
    if (phase == APPROVAL) != (session.role == APPROVER):
        raise AdjudicationError("ROLE_MAY_NOT_WRITE_PHASE")
    flags = list(dict.fromkeys(flags))
    if not set(flags) <= set(FLAGS) or (confidence and confidence not in CONFIDENCE):
        raise AdjudicationError("FLAGS_OR_CONFIDENCE")
    if not isinstance(notes, str):
        raise AdjudicationError("NOTES_TOO_LONG_OR_UNPRINTABLE")
    notes = clean_text(notes)
    if len(notes) > MAX_NOTES:
        raise AdjudicationError("NOTES_TOO_LONG_OR_UNPRINTABLE")
    ack = list(acknowledged_warnings)
    if not all(isinstance(c, str) and c in R.WARNING_CODES for c in ack):
        raise AdjudicationError("BAD_VALUE:acknowledged_warnings")
    ack = sorted(set(ack))
    verdicts = dict(field_verdicts or {})
    if phase == APPROVAL:
        if outcome not in OUTCOMES:
            raise AdjudicationError("UNKNOWN_DECISION")
        reading = clean_reading(reading, item, bundle, partial=True)
        if (outcome == "AMEND") != bool(reading) or verdicts:
            raise AdjudicationError("AMEND_NEEDS_AMENDED_FIELDS_ONLY")
        blind = False
    else:
        reading = clean_reading(reading, item, bundle)
        if phase == INDEPENDENT and (not blind or verdicts or refers_to is not None
                                     or outcome):
            raise AdjudicationError("INDEPENDENT_IS_BLIND_WITHOUT_VERDICTS")
        if phase == AFTER_REVEAL and outcome:
            raise AdjudicationError("VERDICT_FOR_EVERY_COMPARED_FIELD")

    def make(recs: list[dict]) -> dict:
        me = session.login
        new = rubric2(recs)
        stored = reading
        siblings = post_siblings(bundle, item, session.scope)
        if phase == INDEPENDENT and (_of(recs, item_id, bundle.bundle_id, login=me) or any(
                _of(recs, s, bundle.bundle_id, SYSTEM_SHOWN, me) for s in siblings)):
            raise AdjudicationError("SYSTEM_READING_ALREADY_SEEN")  # a marker or a reading
        if phase == AFTER_REVEAL:
            mine = {r["seq"] for r in _of(new, item_id, bundle.bundle_id, INDEPENDENT, me)}
            if (refers_to in mine) != bool(blind) or (not blind and refers_to is not None):
                raise AdjudicationError("AFTER_REVEAL_REFERS_TO_OWN_INDEPENDENT")
            if not blind and mine:  # this form has its independent reading: it was blind
                raise AdjudicationError("NOT_BLIND_BUT_AN_INDEPENDENT_READING_EXISTS")
            post = [i for i, x in bundle.items.items() if x["post_ref"] == item["post_ref"]]
            if not blind and not any(_of(recs, s, bundle.bundle_id, SYSTEM_SHOWN, me)
                                     for s in post):  # not blind: the reveal came first
                raise AdjudicationError("NOT_BLIND_WITHOUT_A_REVEAL")
            if blind and not all(_of(new, s, bundle.bundle_id, INDEPENDENT, me) or _of(
                    recs, s, bundle.bundle_id, SYSTEM_SHOWN, me) for s in siblings):
                raise AdjudicationError("BLIND_FIRST_PER_POST")  # every form saved first
        if phase != APPROVAL:
            done, checks, ctx = check_reading(
                bundle, item, reading, revealed=phase == AFTER_REVEAL, records=recs, login=me,
                flags=flags, confidence=confidence, notes=notes)
            _enforce(checks, ack)
            if phase == AFTER_REVEAL:
                _check_verdicts(bundle, item, done, verdicts, ctx)
            stored = done
        else:
            reviewed = {r["seq"]: r for r in _of(new, item_id, bundle.bundle_id, AFTER_REVEAL)}
            if refers_to not in reviewed:
                old = {r["seq"] for r in _of(recs, item_id, bundle.bundle_id, AFTER_REVEAL)}
                raise AdjudicationError("RUBRIC_1_RECORD_NOT_APPROVABLE" if refers_to in old
                                        else "APPROVAL_REFERS_TO_A_REVIEWED_RECORD")
            if _of([r for r in recs if r.get("phase") != APPROVAL], item_id, bundle.bundle_id,
                   login=me):
                raise AdjudicationError("APPROVER_IS_REVIEWER")
            source = reviewed[refers_to]
            if outcome == "AMEND":
                rows = [r["row"] for r in source["reading"].get(LEVELS, [])]
                ctx = form_context(bundle, item, revealed=True, rows=rows,
                                   earlier_positions=earlier_positions(
                                       recs, bundle, item, source["annotator"]["login"]))
                merged = merge_amendment(source["reading"], reading, ctx)
                _enforce(R.validate(merged, ctx, flags=source["flags"],
                                    confidence=source["confidence"],
                                    notes=source["notes"] or notes,
                                    required=amendment_required(source["reading"], merged,
                                                                reading, ctx)), ack)
            elif ack:
                raise AdjudicationError("WARNINGS_NOT_ACKNOWLEDGED")
        return {"at": (now or datetime.now(UTC)).astimezone(UTC).isoformat(),
                "bundle_id": bundle.bundle_id, "item_id": item_id,
                "annotator": {"login": me, "name": session.name, "role": session.role,
                              "access": session.access},
                "phase": phase, "blind": bool(blind), "reading": stored,
                "field_verdicts": verdicts, "flags": flags, "confidence": confidence,
                "notes": notes, "refers_to": refers_to, "decision": outcome, "rubric": RUBRIC,
                "acknowledged_warnings": ack}

    return make


def build_annotation(records: list[dict], bundle: Bundle, session: Session, *, item_id: str,
                     phase: str, blind: bool, reading: dict,
                     field_verdicts: dict | None = None, flags=(), confidence: str = "",
                     notes: str = "", refers_to: int | None = None, outcome: str | None = None,
                     acknowledged_warnings=(), now: datetime | None = None) -> dict:
    """ONE annotation record, validated against the bundle, the session's role, the rubric (every
    blocking check of Save, the acknowledged warnings; for an AMEND, on the merged reading) and
    ``records`` (what the log already holds): exactly what ``append_annotation`` writes, without
    ``schema``, ``seq`` and ``prev_sha256``, refused with the same codes. Pure: a caller that
    stores it must pass the records it read under its own lock. Every record carries
    ``rubric: 2`` and ``acknowledged_warnings``."""
    return _annotation(bundle, session, item_id, phase, blind, reading, field_verdicts, flags,
                       confidence, notes, refers_to, outcome, acknowledged_warnings, now)(records)


# Written by the hosted site's operator tool (``hosted_admin.py import-log`` and
# ``pull-to-local``) into the adjudication folder: the logins, as the log spells them, that
# review on the hosted site. Their REVIEWER saves here would start a second history of the same
# reviewer, so they are refused (REVIEWS_ON_THE_SITE). A folder without it: as before.
REVIEWS_ON_THE_SITE_FILE = "reviews_on_the_site.json"
REVIEWS_ON_THE_SITE_SCHEMA = "tradingbot.hosted.reviews-on-the-site/1"


def reviews_on_the_site(base: str | Path) -> frozenset[str]:
    """The logins (exact spelling) that review on the hosted site; empty without the file."""
    data = _read_private(Path(base).expanduser() / REVIEWS_ON_THE_SITE_FILE,
                         "reviews-on-the-site marker")
    if data is None:
        return frozenset()
    try:
        raw = json.loads(data)
        logins = raw["logins"]
        if raw.get("schema") != REVIEWS_ON_THE_SITE_SCHEMA or not isinstance(logins, list) \
                or not all(isinstance(x, str) for x in logins):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise AdjudicationError("REVIEWS_ON_THE_SITE_MARKER_UNREADABLE") from None
    return frozenset(logins)


def _not_on_the_site(base: str | Path, session: Session) -> None:
    if session.role == REVIEWER and session.login in reviews_on_the_site(base):
        raise AdjudicationError("REVIEWS_ON_THE_SITE")


def append_annotation(base: str | Path, bundle: Bundle, session: Session, *, item_id: str,
                      phase: str, blind: bool, reading: dict, field_verdicts: dict | None = None,
                      flags=(), confidence: str = "", notes: str = "",
                      refers_to: int | None = None, outcome: str | None = None,
                      acknowledged_warnings=(), now: datetime | None = None) -> dict:
    """Append ONE annotation record (the app's only write): ``build_annotation`` against the
    records already in the log, under the log's lock. What needs no record is checked before
    the log is opened."""
    make = _annotation(bundle, session, item_id, phase, blind, reading, field_verdicts, flags,
                       confidence, notes, refers_to, outcome, acknowledged_warnings, now)
    _not_on_the_site(base, session)  # a reviewer who reviews on the hosted site: not here
    try:
        return append_chained(annotations_path(base), "annotation log", ANNOTATION_SCHEMA,
                              lambda v: make(v.records))
    except RecommendationError as exc:
        raise AdjudicationError(exc.code) from None


# ------------------------------------------------------------------ ground truth


def build_system_shown(records: list[dict], bundle: Bundle, session: Session, item_id: str,
                       now: datetime | None = None) -> list[dict]:
    """The SYSTEM_SHOWN markers ``records`` still lacks before the system's reading of
    ``item_id`` may be served to this reviewer: one (without ``schema``, ``seq``,
    ``prev_sha256``) for EVERY item of the same post within the scope (blind-first holds per
    post). Empty when all exist, and for an approver (who writes no reading)."""
    if session.role != REVIEWER or item_id not in bundle.items:
        return []
    at = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
    return [{"at": at, "bundle_id": bundle.bundle_id, "item_id": sid,
             "annotator": {"login": session.login, "name": session.name,
                           "role": session.role, "access": session.access},
             "phase": SYSTEM_SHOWN, "blind": False, "reading": {}, "field_verdicts": {},
             "flags": [], "confidence": "", "notes": "", "refers_to": None,
             "decision": None, "rubric": RUBRIC, "acknowledged_warnings": []}
            for sid in post_siblings(bundle, bundle.items[item_id], session.scope)
            if not _of(records, sid, bundle.bundle_id, SYSTEM_SHOWN, session.login)]


def mark_system_shown(base: str | Path, bundle: Bundle, session: Session, item_id: str) -> None:
    """Record, BEFORE the system's reading of ``item_id`` is served to a reviewer, that it was
    (once per login and item), for EVERY item of the same post within the scope: blind-first
    holds per post. Raises when it cannot be recorded: the caller then does not show it.
    Approvers write no reading, so they need no marker. One line per append: the first marker
    ``build_system_shown`` still finds missing, until none is."""
    def make(v: Verification) -> dict:
        missing = build_system_shown(v.records, bundle, session, item_id)
        if not missing:
            raise _AlreadyMarked
        return missing[0]

    if session.role != REVIEWER or item_id not in bundle.items:
        return
    _not_on_the_site(base, session)
    while True:
        try:
            append_chained(annotations_path(base), "annotation log", ANNOTATION_SCHEMA, make)
        except _AlreadyMarked:
            return
        except RecommendationError as exc:
            raise AdjudicationError(exc.code) from None


class _AlreadyMarked(Exception):
    pass


def effective_approval(records: list[dict], item_id: str, bundle: Bundle) -> dict | None:
    """The latest APPROVAL of the item, when it still refers to its reviewer's LATEST
    AFTER_REVEAL of the item; a later revision by that reviewer returns it to PROVISIONAL.
    (Pass the records of one rubric.)"""
    approvals = _of(records, item_id, bundle.bundle_id, APPROVAL)
    if not approvals:
        return None
    last = approvals[-1]
    after = {r["seq"]: r for r in _of(records, item_id, bundle.bundle_id, AFTER_REVEAL)}
    reviewed = after.get(last["refers_to"])
    if reviewed is None:
        return None
    by_same = [s for s, r in after.items()
               if r["annotator"]["login"] == reviewed["annotator"]["login"]]
    return last if max(by_same) == reviewed["seq"] else None


def _resolve_one(recs: list[dict], item: dict, bundle: Bundle, rubric: int) -> dict:
    item_id = item["item_id"]
    after = {r["seq"]: r for r in _of(recs, item_id, bundle.bundle_id, AFTER_REVEAL)}
    last = effective_approval(recs, item_id, bundle)
    if last is not None and _outcome(last) in ("ACCEPT", "AMEND"):
        source = after[last["refers_to"]]
        status = "APPROVED" if _outcome(last) == "ACCEPT" else "AMENDED"
        if rubric == RUBRIC:
            ctx = form_context(bundle, item, revealed=True,
                               rows=[r["row"] for r in source["reading"].get(LEVELS, [])])
            reading = merge_amendment(source["reading"], last["reading"], ctx) if \
                status == "AMENDED" else source["reading"]
        else:
            reading = merge_amendment(source["reading"], last["reading"])
        ack = last.get("acknowledged_warnings", []) if status == "AMENDED" else source.get(
            "acknowledged_warnings", [])
    else:
        source = after[max(after)]
        status, reading = "PROVISIONAL", source["reading"]
        ack = source.get("acknowledged_warnings", [])
    independent = _independent_of(recs, source)
    forms = post_forms(bundle, item)
    two = rubric == RUBRIC
    codes: list[str] = []
    if two:  # 14.3: derived values recomputed at the freeze too, whatever was stored
        ctx = form_context(bundle, item, revealed=True,
                           rows=[r["row"] for r in reading.get(LEVELS, [])])
        reading = R.rederive(reading, ctx)
        # 15.4: then the rubric's validation, reported (never refused or repaired further).
        required = amendment_required(source["reading"], reading, last["reading"], ctx) if \
            status == "AMENDED" else set()
        notes = source.get("notes") or (last.get("notes") if status == "AMENDED" else "") or ""
        codes = R.validate(reading, ctx, flags=source.get("flags") or [],
                           confidence=source.get("confidence") or "", notes=notes,
                           required=required).codes
    row = {"schema": GROUND_TRUTH_SCHEMA if two else GROUND_TRUTH_SCHEMA_1, "rubric": rubric,
           "bundle_id": bundle.bundle_id,
           "item_id": item_id, "kind": item["kind"], "set": item["set"],
           "sequence_id": item["sequence_id"], "post_ref": item["post_ref"],
           "form_index": next(n for n, i in enumerate(forms, 1) if i["item_id"] == item_id),
           "forms_in_post": len(forms), "status": status, "reading": reading,
           "field_verdicts": source["field_verdicts"], "blind": source["blind"],
           "independent_reading": independent["reading"] if independent else None,
           "position_after": R.position_after(reading) if two else None,
           "additional_actions": list(reading.get("additional_actions") or []) if two else [],
           "announcement": reading.get("announcement") if two else None,
           "follower_implication": reading.get("follower_implication") if two else None,
           "post_label_overall": None,
           "acknowledged_warnings": list(ack) if two else [],
           "escalated": two and R.FORM_CANNOT_EXPRESS in (source.get("flags") or []),
           "flags": list(source.get("flags") or []), "confidence": source.get("confidence"),
           "reviewer": source["annotator"]["login"],
           "approver": last["annotator"]["login"] if last else None,
           "decision": _outcome(last) if last else None,
           "source_seqs": {"independent": independent["seq"] if independent else None,
                           "after_reveal": source["seq"],
                           "approval": last["seq"] if last else None}}
    if two:
        row["all_readings"] = _all_readings(recs, item_id, bundle)
        row["validation_codes"] = codes
    return row


def _independent_of(recs: list[dict], source: dict) -> dict | None:
    return next((r for r in recs if r["seq"] == source["refers_to"]
                 and r.get("phase") == INDEPENDENT), None)


def _all_readings(recs: list[dict], item_id: str, bundle: Bundle) -> list[dict]:
    """14.8: one entry per reviewer login that saved an AFTER_REVEAL reading of the item (its
    latest), in the order of those records; the resolved reading's reviewer included. It adds
    no rule for choosing the ground truth: it makes agreement between reviewers measurable."""
    latest: dict[str, dict] = {}
    for r in _of(recs, item_id, bundle.bundle_id, AFTER_REVEAL):
        latest[r["annotator"]["login"]] = r
    out = []
    for login, r in sorted(latest.items(), key=lambda kv: kv[1]["seq"]):
        ind = _independent_of(recs, r)
        out.append({"reviewer": login, "reading": r["reading"],
                    "independent_reading": ind["reading"] if ind else None,
                    "blind": r["blind"],
                    "source_seqs": {"independent": ind["seq"] if ind else None,
                                    "after_reveal": r["seq"]}})
    return out


def resolve(records: list[dict], bundle: Bundle) -> list[dict]:
    """Per item: the approver's accepted or amended reading; else the latest AFTER_REVEAL
    reading, PROVISIONAL; with the INDEPENDENT reading it followed (anchoring). Rubric-2 records
    first; an item with rubric-1 records only gets a row marked ``rubric: 1`` (counted, not
    scored). ``post_label_overall``: the strongest label of the post's actions once every form
    of the post has a rubric-2 row (a label-only row: its own post label)."""
    new = rubric2(records)
    old = [r for r in records if "rubric" not in r]
    out = []
    for item_id, item in bundle.items.items():
        if _of(new, item_id, bundle.bundle_id, AFTER_REVEAL):
            out.append(_resolve_one(new, item, bundle, RUBRIC))
        elif _of(old, item_id, bundle.bundle_id, AFTER_REVEAL):
            out.append(_resolve_one(old, item, bundle, 1))
    by_item = {r["item_id"]: r for r in out if r["rubric"] == RUBRIC}
    for row in by_item.values():
        if row["kind"] == "LABEL_ONLY":
            if not row["escalated"]:
                row["post_label_overall"] = row["reading"].get("post_label") or None
            continue
        forms = [by_item.get(f["item_id"]) for f in post_forms(bundle, bundle.items[
            row["item_id"]])]
        # 14.3: null for every row of a post that has an escalated form.
        if all(forms) and not any(f["escalated"] for f in forms):
            row["post_label_overall"] = R.overall_label([f["reading"] for f in forms])
    return out


def _outcome(record: dict) -> str | None:
    """An APPROVAL record's ACCEPT / AMEND / RETURN."""
    return record.get("decision")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _counts(rows: list[dict], old: list[dict]) -> dict:
    """The manifest's counts over the /2 rows and the rubric-1 rows (``verify_versions``
    recomputes them from the files). 15.4: ``with_validation_codes`` counts the /2 rows whose
    ``validation_codes`` is not empty (a consumer counts them apart and does not score them)."""
    every = [*rows, *old]
    return {"items": len(every),
            "by_status": {s: sum(r.get("status") == s for r in every)
                          for s in ("APPROVED", "AMENDED", "PROVISIONAL")},
            "by_rubric": {"1": len(old), "2": len(rows)},
            "escalated": sum(bool(r.get("escalated")) for r in every),
            "with_validation_codes": sum(bool(r.get("validation_codes")) for r in rows)}


def unread_beyond_the_prefix(base: str | Path, bundle: Bundle, records: list[dict]
                             ) -> frozenset[str]:
    """What a freeze would reveal: every form OUTSIDE the first ``scope_sequences`` sequences
    (``ordered(bundle, scope_sequences)``, the forms the approver page shows to the owner without
    his own reading) that the owner has NOT read after the reveal (no rubric-2 AFTER_REVEAL of his,
    ``owner_reviewer``) and that carries a record of ANOTHER login (any but a marker), in this
    bundle. Whatever the list is now: a form listed before a lowering or a shortening, a form of
    an earlier larger scope or a sampled form counts too. With no owner the file can tell, every
    such record counts. Without a reviewers file it cannot tell the prefix: none when the log
    holds no record (but markers), else refused (FREEZE_WITHOUT_A_REVIEWERS_FILE). A reviewers
    file that cannot be read refuses."""
    path = Path(base).expanduser() / "reviewers.toml"
    try:
        reviewers = load_reviewers(path)
    except AdjudicationError as exc:
        if exc.code == "NO_REVIEWERS_FILE" and not any(
                r.get("phase") != SYSTEM_SHOWN for r in records):
            return frozenset()  # nothing to reveal
        if exc.code == "NO_REVIEWERS_FILE":  # it cannot tell what is hidden: closed
            raise AdjudicationError("FREEZE_WITHOUT_A_REVIEWERS_FILE") from None
        raise
    owner = owner_reviewer(reviewers)
    prefix = {i["item_id"] for _sid, items in ordered(bundle, reviewers.scope_sequences)
              for i in items}
    read = {r.get("item_id") for r in rubric2(records)
            if owner is not None and r.get("phase") == AFTER_REVEAL
            and r.get("bundle_id") == bundle.bundle_id
            and (r.get("annotator") or {}).get("login") == owner}
    return frozenset(r["item_id"] for r in records
                     if r.get("bundle_id") == bundle.bundle_id and r.get("item_id") in bundle.items
                     and r["item_id"] not in prefix
                     and r["item_id"] not in read
                     and r.get("phase") != SYSTEM_SHOWN
                     and (owner is None or (r.get("annotator") or {}).get("login") != owner))


def freeze(base: str | Path, now: datetime | None = None, *,
           reveal_listed: bool = False) -> tuple[Path, dict]:
    """Write the next ``versions/ground_truth_v<N>.jsonl`` and its manifest (never overwrites).
    Refused (FREEZE_WOULD_REVEAL_LISTED, nothing written) while a form beyond the first
    ``scope_sequences`` that the owner has not read after the reveal carries another login's
    record (``unread_beyond_the_prefix``: a listed form, or one listed before a lowering): the
    frozen file and its counts would show them; without a reviewers file while the log holds records
    (FREEZE_WITHOUT_A_REVIEWERS_FILE). ``reveal_listed``: the owner's explicit override, which
    the manifest records with the NUMBER of such forms (never which; None when it cannot be
    told): ``reveal_listed`` and ``listed_forms_revealed``."""
    base = Path(base).expanduser()
    check_folders(base, media=True)
    bundle = load_bundle(base / "bundle", RESTRICTED)
    if bundle_digest(base / "bundle") != bundle.bundle_id:  # the owner's tool reads every file
        raise AdjudicationError("BUNDLE_ID_MISMATCH")
    log = read_annotations(base)
    if not log.ok:
        raise AdjudicationError("ANNOTATION_LOG_FAILS_VERIFICATION")
    try:
        revealed: int | None = len(unread_beyond_the_prefix(base, bundle, log.records))
    except AdjudicationError as exc:
        if exc.code != "FREEZE_WITHOUT_A_REVIEWERS_FILE" or not reveal_listed:
            raise
        revealed = None  # overridden, and no reviewers file to tell how many
    if revealed and not reveal_listed:
        raise AdjudicationError("FREEZE_WOULD_REVEAL_LISTED")
    rows = resolve(log.records, bundle)
    old = [r for r in rows if r["rubric"] != RUBRIC]  # 14.8: never in the /2 file
    versions = base / "versions"
    with PrivateDir(versions / "manifest", "versions folder", create=True) as d:
        taken = [int(m.group(1)) for n in os.listdir(d.fd)
                 if (m := re.fullmatch(r"ground_truth_v(\d+)(\.rubric1)?\.jsonl", n))]
        n = max(taken, default=0) + 1
        data = "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n"
                       for r in rows if r["rubric"] == RUBRIC).encode("utf-8")
        old_data = "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n"
                           for r in old).encode("utf-8")
        name = f"ground_truth_v{n}.jsonl"
        old_name = f"ground_truth_v{n}.rubric1.jsonl" if old else None
        manifest = {"schema": GROUND_TRUTH_SCHEMA + ":manifest", "version": n, "file": name,
                    "sha256": _sha(data), "bundle_id": bundle.bundle_id, "rubric": RUBRIC,
                    "created_at": (now or datetime.now(UTC)).astimezone(UTC).isoformat(),
                    "annotation_log": {"count": log.count, "head_sha256": log.head},
                    **_counts([r for r in rows if r["rubric"] == RUBRIC], old),
                    "reveal_listed": reveal_listed, "listed_forms_revealed": revealed,
                    "rubric1": {"file": old_name, "schema": GROUND_TRUTH_SCHEMA_1,
                                "sha256": _sha(old_data) if old else None,
                                "items": len(old)}}
        d.create(name, data)
        if old_name:
            d.create(old_name, old_data)
        d.create(f"ground_truth_v{n}.manifest.json",
                 json.dumps(manifest, indent=1, sort_keys=True).encode("utf-8") + b"\n")
    return versions / name, manifest


def verify_versions(base: str | Path) -> list[tuple[str, bool]]:
    """Each frozen version's file against the sha256 its manifest records; for a rubric-2
    manifest also the rubric-1 sibling's sha256 and (15.4) the manifest's counts against the
    rows of the two files."""
    versions = Path(base).expanduser() / "versions"
    out = []
    for m in sorted(versions.glob("ground_truth_v*.manifest.json")):
        manifest = json.loads(_read_private(m, "version manifest") or b"{}")
        data = _read_private(versions / str(manifest.get("file")), "frozen version")
        ok = data is not None and _sha(data) == manifest.get("sha256")
        old = manifest.get("rubric1") or {}
        old_data = b""
        if ok and old.get("file"):  # 14.8: the rubric-1 sibling file, when there is one
            old_data = _read_private(versions / str(old["file"]), "frozen version")
            ok = old_data is not None and _sha(old_data) == old.get("sha256")
        if ok and manifest.get("rubric") == RUBRIC:
            try:
                rows = [json.loads(x) for x in data.decode("utf-8").splitlines() if x.strip()]
                olds = [json.loads(x) for x in old_data.decode("utf-8").splitlines()
                        if x.strip()]
                counts = _counts(rows, olds)
            except (ValueError, AttributeError, TypeError):
                ok = False
            else:
                ok = all(manifest.get(k) == v for k, v in counts.items()) and \
                    old.get("items") == len(olds)
        out.append((m.name, ok))
    return out


HIDDEN = "HIDDEN"  # an approver's status of a listed form not yet read by the owner (below)


def owner_reviewer(reviewers: Reviewers) -> str | None:
    """The owner's own REVIEWER identity: the login of the reviewers file's ONE REVIEWER entry
    without ``@`` (a local identity; ``hosted_admin.py sync-reviewers`` takes the same entry by
    default). None when the file has none or more than one: the approver page then cannot tell
    which readings are the owner's, and hides every listed form (``hidden_from_the_approver``)."""
    local = [e.login for e in reviewers.entries.values()
             if e.role == REVIEWER and "@" not in e.login]
    return local[0] if len(local) == 1 else None


def listed_forms(bundle: Bundle, scope: int | Scope | None) -> list[str]:
    """The forms a scope offers beyond its first N: its listed sequences' forms, in review order
    (a listed id inside the first N is the prefix's, offered as before). None for a plain count."""
    first, listed = scope_parts(scope)
    if not listed:
        return []
    prefix = {i["item_id"] for _, items in ordered(bundle, first) for i in items}
    return [i["item_id"] for _, items in ordered(bundle, scope) for i in items
            if i["item_id"] not in prefix]


def hidden_from_the_approver(bundle: Bundle, records: list[dict], scope: int | Scope | None,
                             owner: str | None) -> frozenset[str]:
    """The listed forms (``listed_forms``) the approver page hides: the system's reading, every
    other reading and every status, count or queue place built on them. Each one PER FORM until
    the owner's OWN rubric-2 AFTER_REVEAL of THAT form is in ``records`` (his INDEPENDENT is
    not enough; a reveal of another form of the post leaves this one hidden). ``owner``: his
    login (``owner_reviewer``); None hides every listed form. The prefix is never hidden."""
    forms = listed_forms(bundle, scope)
    if owner is None:
        return frozenset(forms)
    read = {r.get("item_id") for r in rubric2(records)
            if r.get("phase") == AFTER_REVEAL and r.get("bundle_id") == bundle.bundle_id
            and (r.get("annotator") or {}).get("login") == owner}
    return frozenset(f for f in forms if f not in read)


def without_system_readings(bundle: Bundle, hidden: frozenset[str]) -> Bundle:
    """The bundle with the system's reading of the ``hidden`` items removed (``ai`` None, no
    levels, holds or mapping): what a page that hides them holds. The same object when none is."""
    if not hidden:
        return bundle
    return replace(bundle, items={
        k: ({**i, "ai": None, "levels": [], "holds": {}, "mapping": {}} if k in hidden else i)
        for k, i in bundle.items.items()})


@dataclass
class Progress:
    done: int = 0
    total: int = 0
    sequences_done: int = 0
    sequences: int = 0
    status: dict[str, str] = field(default_factory=dict)  # item_id -> status


def progress(bundle: Bundle, records: list[dict], session: Session,
             hidden: frozenset[str] = frozenset()) -> Progress:
    """Per item for this session, under rubric 2 (rubric-1 records do not count): a reviewer's
    OPEN / INDEPENDENT_SAVED / DONE; an approver's NOT_REVIEWED / AWAITING / RETURNED / DECIDED.
    ``hidden`` (``hidden_from_the_approver``): those items are HIDDEN, never done, whatever
    their records hold (none of which is read)."""
    records = rubric2(records)
    in_scope = [i["item_id"] for _, items in ordered(bundle, session.scope) for i in items]
    p = Progress(total=len(in_scope))
    for item_id in in_scope:
        if item_id in hidden:
            s = HIDDEN
        elif session.role == REVIEWER:
            phases = {r["phase"] for r in _of(records, item_id, bundle.bundle_id,
                                              login=session.login)}
            s = "DONE" if AFTER_REVEAL in phases else "INDEPENDENT_SAVED" if (
                INDEPENDENT in phases) else "OPEN"
        else:
            appr = effective_approval(records, item_id, bundle)
            s = ("NOT_REVIEWED" if not _of(records, item_id, bundle.bundle_id, AFTER_REVEAL)
                 else "AWAITING" if appr is None else "RETURNED"
                 if _outcome(appr) == "RETURN" else "DECIDED")
        p.status[item_id] = s
        p.done += s in ("DONE", "DECIDED")
    scoped = [(sid, items) for sid, items in ordered(bundle, session.scope) if sid is not None]
    p.sequences = len(scoped)
    p.sequences_done = sum(all(p.status[i["item_id"]] in ("DONE", "DECIDED") for i in items)
                           for _sid, items in scoped)
    return p
