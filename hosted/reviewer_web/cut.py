"""The published part of a local bundle (the "cut"), checked as the store checks it, measured
against another cut, and its digest: without a database.

``scripts/hosted_admin.py publish-bundle`` uploads ``subset(base, scope)``; ``AdminStore.publish_bundle``
stores it after ``validate``; ``transfer_lines`` sets out, in three columns, what the cut of the
first N alone publishes, what the cut with a list re-sends in all and what the list adds, every
number read off the two cuts' own sets (``plan``); ``digest`` names a cut (and, from the stored
hashes, what the store holds), so that a check-only, the real publish and the store can be matched.

Pure: it imports the core only (no database driver, no store, no web code), so a tool on the
operator's Mac can compute a publication's numbers with no database address in reach.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from pathlib import Path

from tradingbot.runtime import adjudication as A

BUNDLE_FILES = ("manifest.json", "sequences.jsonl", "items.jsonl", "posts.jsonl")
# What is published of a line: the keys the loader reads (``adjudication._item``, ``_ai``,
# ``_levels``, ``_holds``, ``_mapping``, ``_post``) and a page or a check of the site uses.
# Nothing else of a line leaves the Mac; ``parity_problems`` compares the loaded result with the
# full bundle's, so a key that matters and is missing here fails the publication.
ITEM_KEYS = ("item_id", "kind", "sequence_id", "post_ref", "slot", "order_in_sequence",
             "context_refs", "ai", "holds", "mapping")  # not ``set``: no page shows it
STUB_KEYS = ("item_id", "kind", "post_ref", "slot", "order_in_sequence")  # form numbering
AI_KEYS = ("post_label", "action", "family", "instrument_as_read", "side", "effect", "timing",
           "explicit", "ambiguities", "idea_ref")
AI_PARTS = {"entry": ("price", "role", "exactness"), "stop": ("price",),
            "amendment": ("field", "from", "to"),
            "position_context": ("state", "side", "last_stop")}
AI_LISTS = {"targets": ("price",),
            "levels": ("n", "price", "role", "exactness", "contract_month")}
HOLD_KEYS = ("status", "reasons")
MAPPING_KEYS = ("reference_series", "proposed_execution_instrument", "basis_treatment",
                "approved")
POST_KEYS = ("post_ref", "published_at", "text", "media", "revision", "numbers", "reply_to",
             "quotes")  # a form's own post
CONTEXT_KEYS = ("post_ref", "published_at", "text")  # a post shown as context: its text only
MANIFEST_KEYS = ("schema", "bundle_id", "families")
STUB_TIME = "1970-01-01T00:00:00+00:00"  # of a post that is named by its id only
MAX_MEDIA_BYTES = 4 * 1024 * 1024  # the store's limit of one image
_IMAGE_TYPES = dict(zip(A._MAGIC, ("image/png", "image/jpeg", "image/gif", "image/gif"),
                        strict=True))


def refused(code: str) -> A.AdjudicationError:
    return A.AdjudicationError(code)


def image_type(data: bytes) -> str | None:
    """The content type of an image the workspace serves (PNG, JPEG, GIF, WEBP), else None."""
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return next((t for magic, t in _IMAGE_TYPES.items() if data.startswith(magic)), None)


# ------------------------------------------------------------------ the cut


def _json_lines(data: bytes) -> list[tuple[str, dict]]:
    """(line, row) of a bundle file, split exactly as the loader splits it."""
    return [(line, json.loads(line)) for line in data.decode("utf-8").splitlines()
            if line.strip()]


def _jsonl(lines) -> bytes:
    return "".join(f"{line}\n" for line in lines).encode("utf-8")


def _dump(row: dict) -> str:
    return json.dumps(row, ensure_ascii=False, sort_keys=True)


def _keep(raw, keys):
    return {k: raw[k] for k in keys if k in raw} if isinstance(raw, dict) else raw


def _read_keys(row: dict) -> dict:
    """An item line with the keys the loader reads, at every level."""
    out = _keep(row, ITEM_KEYS)
    ai = out.get("ai")
    if isinstance(ai, dict):
        out["ai"] = {
            **_keep(ai, AI_KEYS),
            **{k: _keep(ai[k], keys) for k, keys in AI_PARTS.items() if k in ai},
            **{k: [_keep(x, keys) for x in ai[k]] if isinstance(ai[k], list) else ai[k]
               for k, keys in AI_LISTS.items() if k in ai}}
    if isinstance(out.get("holds"), dict):
        out["holds"] = {k: _keep(v, HOLD_KEYS) for k, v in out["holds"].items()}
    if "mapping" in out:
        out["mapping"] = _keep(out["mapping"], MAPPING_KEYS)
    return out


@dataclasses.dataclass(frozen=True)
class Plan:
    """What a cut publishes, as the cut's own sets (never read back off a row's shape)."""

    offered: frozenset  # items published whole: the forms the scope offers
    own: frozenset  # posts published whole: text, numbers, links, images
    context: frozenset  # posts published as an earlier post: time and text only
    named: frozenset  # posts published by id only (the target of an own post's reply or quote)
    stubs: frozenset  # items published as a stub: their place among their post's forms
    market: frozenset  # of the stubs, those that also carry the market code
    sequences: frozenset  # the sequences offered (their post_refs are published)


@dataclasses.dataclass(frozen=True)
class Cut:
    """One cut: the four published files, its images and its plan."""

    files: tuple
    media: dict
    plan: Plan


def load(base: Path) -> tuple[A.Bundle, list[bytes]]:
    """The verified local bundle (FULL) and its four files' bytes: read once for any number of
    cuts."""
    root = base / "bundle"
    full = A.load_bundle(root, A.FULL)
    raw = [A._read(root, name) for name in BUNDLE_FILES]
    if A.bundle_from_bytes(*raw, access=A.FULL) != dataclasses.replace(full, root=None):
        raise refused("BUNDLE_CHANGED_WHILE_READ")
    return full, raw


def plan(full: A.Bundle, scope: int | A.Scope) -> Plan:
    """The sets of the published part of a reviewer of ``scope`` (see ``subset``)."""
    shown = [i for _sid, items in A.ordered(full, scope) for i in items]
    ids = {i["item_id"] for i in shown}
    own = {i["post_ref"] for i in shown}
    context = {r for i in shown for r in i["context_refs"]} - own
    named = {full.posts[r][k] for r in own for k in ("reply_to", "quotes")
             if full.posts[r][k]} - own - context
    forms = {i["post_ref"] for i in shown if i["kind"] == "INSTRUCTION"}
    numbered = {i for i, x in full.items.items() if i not in ids
                and x["kind"] == "INSTRUCTION" and x["post_ref"] in forms}
    before = set()  # stubs that come before a form in scope: their market is read
    for item in shown:
        for form in A.post_forms(full, item):
            if form["item_id"] == item["item_id"]:
                break
            before.add(form["item_id"])
    in_scope = {sid for sid, _items in A.ordered(full, scope) if sid is not None}
    return Plan(frozenset(ids), frozenset(own), frozenset(context), frozenset(named),
                frozenset(numbered), frozenset(numbered & before), frozenset(in_scope))


def make(full: A.Bundle, raw: list[bytes], scope: int | A.Scope) -> Cut:
    """The cut of ``scope`` from a bundle ``load`` read: its four files, images and plan."""
    p = plan(full, scope)
    sequences = [_dump({"sequence_id": s["sequence_id"], "review_order": s["review_order"],
                        "post_refs": [r for r in s["post_refs"] if r in p.own]
                        if s["sequence_id"] in p.sequences else []}) for s in full.sequences]
    items = []
    for _line, row in _json_lines(raw[2]):
        if row["item_id"] in p.offered:
            row = _read_keys(row)
            ref = (row.get("ai") or {}).get("idea_ref")
            gone = ref in full.items and ref not in p.offered | p.stubs
            if gone and full.items[ref]["sequence_id"] is not None:
                row["ai"] = {**row["ai"], "idea_ref": full.items[ref]["sequence_id"]}
            items.append(_dump(row))
        elif row["item_id"] in p.stubs:
            market = {"ai": {"family": (row.get("ai") or {}).get("family")}} \
                if row["item_id"] in p.market else {}
            items.append(_dump({**_keep(row, STUB_KEYS), **market}))
    posts = []
    for _line, row in _json_lines(raw[3]):
        ref = row.get("post_ref")
        if ref in p.own:
            posts.append(_dump(_keep(row, POST_KEYS)))
        elif ref in p.context:
            posts.append(_dump(_keep(row, CONTEXT_KEYS)))
        elif ref in p.named:
            posts.append(_dump({"post_ref": ref, "published_at": STUB_TIME, "text": ""}))
    media = {name: A.read_media(full, ref, name)
             for ref in sorted(p.own) for name in full.posts[ref]["media"]}
    manifest = json.dumps(_keep(full.manifest, MANIFEST_KEYS), sort_keys=True).encode("utf-8")
    return Cut((manifest, _jsonl(sequences), _jsonl(items), _jsonl(posts)), media, p)


def subset(base: Path, scope: int | A.Scope) -> tuple[A.Bundle, list[bytes], dict[str, bytes]]:
    """(the verified local bundle, the four files of its published part, that part's images).

    The part holds what a page of a reviewer of the first ``scope`` sequences (an ``A.Scope``:
    and of its listed ones) shows or a check of the site reads, and nothing else:

    * the items ``ordered(bundle, scope)`` offers (those of no sequence only when the scope
      covers every sequence), with the keys the loader reads (``ITEM_KEYS`` and below);
    * the OWN post of each such item whole (text, numbers, links) and its images: the only
      images a page shows; a post shown as context with its time and text only; a post that is
      only named (the target of an own post's reply or quote) as a stub without text;
    * EVERY sequence id with its place in the review order (the ``idea`` choices and the scope
      rule read them), nothing else of a sequence outside the scope;
    * an instruction item outside the scope that shares its post with an item inside it, as a
      stub: its place among the post's forms ("form k of m" counts it), and its market only when
      it comes before a form in scope (``position_compared`` reads the earlier forms' markets);
    * a system reading that refers (``ai.idea_ref``) to an item left out refers to that item's
      sequence instead, which reads as the same idea association;
    * of the manifest: schema, the ORIGINAL ``bundle_id`` (the records carry it), the families.

    ``parity_problems`` (scripts/hosted_admin.py) proves that none of this changes what the
    reviewer sees."""
    full, raw = load(base)
    cut = make(full, raw, scope)
    return full, list(cut.files), cut.media


def cuts(base: Path, first: int, scope: A.Scope) -> tuple[A.Bundle, Cut, Cut]:
    """(the bundle, the cut of the first ``first`` alone, the cut of ``scope``): the bundle read
    once for both."""
    full, raw = load(base)
    return full, make(full, raw, first), make(full, raw, scope)


# ------------------------------------------------------------------ the store's checks, the digest


def validate(manifest: bytes, sequences: bytes, items: bytes, posts: bytes,
             media: dict[str, bytes]) -> tuple[A.Bundle, list[tuple[str, str, str, bytes, str]]]:
    """What ``AdminStore.publish_bundle`` checks before it stores a publication (the checks that
    need no database), and refuses with the same codes: the four files load as the site loads
    them, the images are exactly the ones their posts list (MEDIA_NOT_AS_LISTED), none is over
    the store's limit (MEDIA_TOO_LARGE), each is an image (MEDIA_NOT_AN_IMAGE). Returns (the
    bundle, a row per image: name, the first post that lists it, content type, bytes, sha256)."""
    bundle = A.bundle_from_bytes(manifest, sequences, items, posts, access=A.FULL)
    listed: dict[str, str] = {}
    for ref, post in bundle.posts.items():
        for name in post["media"]:
            listed.setdefault(name, ref)
    if set(listed) != set(media):
        raise refused("MEDIA_NOT_AS_LISTED")
    rows = []
    for name, ref in listed.items():
        if len(media[name]) > MAX_MEDIA_BYTES:
            raise refused("MEDIA_TOO_LARGE")
        kind = image_type(media[name])
        if kind is None:
            raise refused("MEDIA_NOT_AN_IMAGE")
        rows.append((name, ref, kind, media[name], hashlib.sha256(media[name]).hexdigest()))
    return bundle, rows


def store_refusal(files, media: dict[str, bytes]) -> str | None:
    """The code the store's pre-database checks would refuse this publication with, else None."""
    try:
        validate(*files, media)
    except A.AdjudicationError as exc:
        return exc.code
    return None


def digest_from_hashes(file_hashes, image_hashes: dict[str, str]) -> str:
    """The digest of a publication from its four files' sha256 (in ``BUNDLE_FILES`` order) and
    its images' sha256 by name: sha256 over ``<file>\\0<sha256>\\n`` of the four files, then
    ``media/<name>\\0<sha256>\\n`` of every image in name order. What the store holds gives it
    from its stored hashes (``AdminStore.published_files``), a cut from its bytes (``digest``)."""
    lines = [f"{name}\0{h}\n" for name, h in zip(BUNDLE_FILES, file_hashes, strict=True)]
    lines += [f"media/{name}\0{image_hashes[name]}\n" for name in sorted(image_hashes)]
    return hashlib.sha256("".join(lines).encode("utf-8")).hexdigest()


def digest(files, media: dict[str, bytes]) -> str:
    """A cut's digest (``digest_from_hashes`` of its bytes): a check-only and the real publish of
    the same cut, and the store that holds it, give the same."""
    return digest_from_hashes([hashlib.sha256(f).hexdigest() for f in files],
                              {n: hashlib.sha256(d).hexdigest() for n, d in media.items()})


# ------------------------------------------------------------------ one cut against another

ORIGINS = (("LISTED", "the listed sequences' own posts and history"),
           ("UNLISTED_CHECK", "unlisted sequences beyond the first {first}, CHECK"),
           ("UNLISTED_DESIGN", "unlisted sequences beyond the first {first}, DESIGN or no set"),
           ("PREFIX", "the first {first}'s sequences (their history)"),
           ("SAMPLED", "sampled posts of no sequence"),
           ("NONE", "posts of no sequence and no form"))


def _origin(full: A.Bundle, scope: A.Scope):
    """Where a post that a cut publishes without its own form comes from: a form it carries
    first (an unlisted sequence's, by its set; a listed one's; a sampled post's), then a
    sequence's ``post_refs`` that list it (unlisted, listed, the prefix's), else none. A post
    carrying an unlisted sequence's form is never counted under another origin."""
    first, listed = scope.first, set(scope.listed)
    place = {s["sequence_id"]: n for n, s in enumerate(full.sequences, 1)}
    kind = {s["sequence_id"]: s.get("set") for s in full.sequences}
    listed_beyond = {s for s in listed if place[s] > first}
    others = {s for s, n in place.items() if n > first} - listed_beyond
    check = {s for s in others if kind[s] == "CHECK"}
    prefix = {s for s, n in place.items() if n <= first}
    forms_of: dict[str, set] = {}
    for item in full.items.values():
        forms_of.setdefault(item["post_ref"], set()).add(item["sequence_id"])
    history: dict[str, set] = {}
    for s in full.sequences:
        for r in s["post_refs"]:
            history.setdefault(r, set()).add(s["sequence_id"])

    def origin(ref: str) -> str:
        f, h = forms_of.get(ref, set()), history.get(ref, set())
        for owners in (f, h):
            if owners & check:
                return "UNLISTED_CHECK"
            if owners & (others - check):
                return "UNLISTED_DESIGN"
            if owners & listed_beyond:
                return "LISTED"
            if owners is f and None in owners:
                return "SAMPLED"
            if owners & prefix:
                return "PREFIX"
        return "NONE"

    return origin


def list_lines(bundle: A.Bundle, scope: A.Scope) -> list[str]:
    """The two lines every command that takes a list prints FIRST (before a refusal): the listed
    sequences by the local bundle's ``set`` (which is never published) and the list's sha256 in
    its canonical form (``A.list_sha256``)."""
    first, listed = A.scope_parts(scope)
    check, design, other, inside = A.listed_by_set(bundle, scope)
    return [(f"listed sequences by set: CHECK {check} | DESIGN {design} | no set {other} | "
             f"inside the first {first} {inside}"),
            (f"list sha256 (canonical: {A.LIST_KEY} = [...], one id per line, in the list's "
             f"order): {A.list_sha256(listed)}")]


def _rows(data: bytes) -> dict[str, str]:
    """{item id: its published line} of an items file."""
    return {row["item_id"]: line for line, row in _json_lines(data)}


def transfer_lines(full: A.Bundle, scope: A.Scope, before: Cut, after: Cut) -> list[str]:
    """The lines the operator tool and the workspace tool print for a list: three columns (the
    first N alone: what is published today; with the list: what a publish re-sends in all; new:
    what the list adds), every number read off the two cuts' own sets; then the list by set, the
    forms that lose the blind step, the store's pre-database checks and both cuts' digests.
    Counts, bytes and digests only: never an id, a ref or a name."""
    first = scope.first
    p0, p1 = before.plan, after.plan
    origin = _origin(full, scope)
    new_own = p1.own - p0.own
    new_ctx = p1.context - p0.context - p0.own
    new_named = p1.named - p0.named - p0.context - p0.own
    new_stubs = p1.stubs - p0.stubs
    rows0, rows1 = _rows(before.files[2]), _rows(after.files[2])
    changed = {i for i in p0.stubs & p1.stubs if rows0[i] != rows1[i]}
    gained = (p1.market - p0.market) - new_stubs  # a stub in both cuts that gains its market
    became = p0.stubs & p1.offered  # a stub of the first N published whole with the list
    charts0, charts1 = set(before.media), set(after.media)

    def size(media, names):
        return sum(len(media[n]) for n in names)

    def over(media, names):
        return sum(len(media[n]) > MAX_MEDIA_BYTES for n in names)

    def by(refs):
        found = {k: 0 for k, _label in ORIGINS}
        for r in refs:
            found[origin(r)] += 1
        return found

    def row(label, a, b, c):
        return f"  {label} | {a} | {b} | {c}"

    lines = [(f"transfer accounting, three columns | the first {first} alone (published today) | "
              "with the list (what a publish re-sends in all) | new (what the list adds)"),
             row("items published whole (forms, with the system's readings)", len(p0.offered),
                 len(p1.offered), len(p1.offered - p0.offered)),
             row("  of them stubs of the first alone that become whole forms", "-", "-",
                 len(became)),
             row("posts published whole (text, numbers, links, charts)", len(p0.own),
                 len(p1.own), len(new_own)),
             row("  of them published before as an earlier post (time and text)", "-", "-",
                 len(new_own & p0.context)),
             row("earlier posts (time and text), all", len(p0.context), len(p1.context),
                 len(new_ctx))]
    for (key, label), a, b, c in _by_origin(by(p0.context), by(p1.context), by(new_ctx)):
        lines.append(row(f"  of {label.format(first=first)}", a, b, c))
    lines.append(row("posts published by id only (a reply's or a quote's target), all",
                     len(p0.named), len(p1.named), len(new_named)))
    for (key, label), a, b, c in _by_origin(by(p0.named), by(p1.named), by(new_named)):
        lines.append(row(f"  of {label.format(first=first)}", a, b, c))
    lines += [
        row("stubs (an unlisted form's place among its post's forms; no reading)",
            len(p0.stubs), len(p1.stubs), len(new_stubs)),
        row("  of them carrying a market code", len(p0.market), len(p1.market),
            len((p1.market & new_stubs) | gained)),
        row("  stubs in both cuts whose published row changes (a market code gained)", "-", "-",
            len(changed)),
        row("charts", len(charts0), len(charts1), len(charts1 - charts0)),
        row("chart bytes", size(before.media, charts0), size(after.media, charts1),
            size(after.media, charts1 - charts0)),
        row(f"charts over the store's limit of {MAX_MEDIA_BYTES} bytes",
            over(before.media, charts0), over(after.media, charts1),
            over(after.media, charts1 - charts0)),
        row("files' bytes (manifest, sequences, items, posts; new: the size difference, not "
            "bytes added)", sum(map(len, before.files)),
            sum(map(len, after.files)),
            sum(map(len, after.files)) - sum(map(len, before.files))),
    ]
    place = {s["sequence_id"]: n for n, s in enumerate(full.sequences, 1)}
    beyond = {s for s in scope.listed if place[s] > first}
    prefix = [i for _sid, items in A.ordered(full, first) for i in items]
    forms = [i for i in full.items.values() if i["sequence_id"] in beyond]
    prefix_posts = {i["post_ref"] for i in prefix}
    inside = A.listed_by_set(full, scope)[3]
    refusal = store_refusal(after.files, after.media)
    return lines + [
        (f"offered: the first {min(first, len(full.sequences))} sequence(s), {len(prefix)} "
         f"form(s); listed {len(beyond)} sequence(s) beyond them, {len(forms)} form(s); listed "
         f"ids inside the first {first}, offered once: {inside}"),
        (f"listed forms on a post with a form of the first {first} (no blind step once that form "
         f"was revealed): {sum(i['post_ref'] in prefix_posts for i in forms)}"),
        (f"id-level changes, in no row above: the listed sequences' post_refs (sequences file) | "
         f"forms of the first {first} whose published row changes (an idea_ref that now names a "
         f"published form, not its sequence): "
         f"{sum(rows0[i] != rows1[i] for i in p0.offered if i in rows1)}"),
        ("the store's pre-database checks (AdminStore.publish_bundle's, no database): "
         + (f"REFUSED {refusal}" if refusal else "PASS")),
        f"cut digest with the list: {digest(after.files, after.media)}",
        f"cut digest of the first {first} alone: {digest(before.files, before.media)}",
    ]


def _by_origin(a: dict, b: dict, c: dict):
    return [((key, label), a[key], b[key], c[key]) for key, label in ORIGINS]
