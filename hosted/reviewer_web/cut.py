"""The published part of a local bundle (the "cut"), checked as the store checks it, measured
against another cut, and its digest: without a database.

``scripts/hosted_admin.py publish-bundle`` uploads ``subset(base, scope)``; ``AdminStore.publish_bundle``
stores it after ``validate``; ``transfer_lines`` says what one cut adds to another (counted from
the two cuts' own files: what a page of the larger scope shows that the smaller one's publication
does not hold) and ``digest`` names a cut, so that a check-only and the real publish can be matched.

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
    root = base / "bundle"
    full = A.load_bundle(root, A.FULL)
    raw = [A._read(root, name) for name in BUNDLE_FILES]
    if A.bundle_from_bytes(*raw, access=A.FULL) != dataclasses.replace(full, root=None):
        raise refused("BUNDLE_CHANGED_WHILE_READ")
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
    sequences = [_dump({"sequence_id": s["sequence_id"], "review_order": s["review_order"],
                        "post_refs": [r for r in s["post_refs"] if r in own]
                        if s["sequence_id"] in in_scope else []}) for s in full.sequences]
    items = []
    for _line, row in _json_lines(raw[2]):
        if row["item_id"] in ids:
            row = _read_keys(row)
            ref = (row.get("ai") or {}).get("idea_ref")
            gone = ref in full.items and ref not in ids | numbered
            if gone and full.items[ref]["sequence_id"] is not None:
                row["ai"] = {**row["ai"], "idea_ref": full.items[ref]["sequence_id"]}
            items.append(_dump(row))
        elif row["item_id"] in numbered:
            market = {"ai": {"family": (row.get("ai") or {}).get("family")}} \
                if row["item_id"] in before else {}
            items.append(_dump({**_keep(row, STUB_KEYS), **market}))
    posts = []
    for _line, row in _json_lines(raw[3]):
        ref = row.get("post_ref")
        if ref in own:
            posts.append(_dump(_keep(row, POST_KEYS)))
        elif ref in context:
            posts.append(_dump(_keep(row, CONTEXT_KEYS)))
        elif ref in named:
            posts.append(_dump({"post_ref": ref, "published_at": STUB_TIME, "text": ""}))
    media = {name: A.read_media(full, ref, name)
             for ref in sorted(own) for name in full.posts[ref]["media"]}
    manifest = json.dumps(_keep(full.manifest, MANIFEST_KEYS), sort_keys=True).encode("utf-8")
    return full, [manifest, _jsonl(sequences), _jsonl(items), _jsonl(posts)], media


# ------------------------------------------------------------------ the store's checks, the digest


def validate(manifest: bytes, sequences: bytes, items: bytes, posts: bytes,
             media: dict[str, bytes]) -> tuple[A.Bundle, list[tuple[str, str, str, bytes, str]]]:
    """What ``AdminStore.publish_bundle`` checks before it stores a publication, and refuses
    with the same codes: the four files load as the site loads them, the images are exactly the
    ones their posts list (MEDIA_NOT_AS_LISTED), none is over the store's limit (MEDIA_TOO_LARGE),
    each is an image (MEDIA_NOT_AN_IMAGE). Returns (the bundle, a row per image: name, the first
    post that lists it, content type, bytes, sha256)."""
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


def store_refusal(files: list[bytes], media: dict[str, bytes]) -> str | None:
    """The code the store would refuse this publication with (``validate``), else None."""
    try:
        validate(*files, media)
    except A.AdjudicationError as exc:
        return exc.code
    return None


def digest(files: list[bytes], media: dict[str, bytes]) -> str:
    """The cut's name: sha256 over ``<file>\\0<sha256 of its bytes>\\n`` of the four published
    files in their fixed order, then ``media/<name>\\0<sha256 of its bytes>\\n`` of every image in
    name order. A check-only and the real publish of the same cut print the same digest."""
    lines = [f"{name}\0{hashlib.sha256(data).hexdigest()}\n"
             for name, data in zip(BUNDLE_FILES, files, strict=True)]
    lines += [f"media/{name}\0{hashlib.sha256(media[name]).hexdigest()}\n" for name in sorted(media)]
    return hashlib.sha256("".join(lines).encode("utf-8")).hexdigest()


# ------------------------------------------------------------------ one cut against another


def _posts(data: bytes) -> dict[str, str]:
    """{post ref: WHOLE, CONTEXT or NAMED} of a published posts file, by the keys ``subset``
    writes: an own post whole, an earlier post's time and text, a named post's id only."""
    out = {}
    for _line, row in _json_lines(data):
        if set(row) <= set(CONTEXT_KEYS):
            named = row.get("published_at") == STUB_TIME and row.get("text") == ""
            out[row["post_ref"]] = "NAMED" if named else "CONTEXT"
        else:
            out[row["post_ref"]] = "WHOLE"
    return out


def _stubs(data: bytes) -> dict[str, bool]:
    """{item id: carries a market code} of the stubs of a published items file."""
    return {row["item_id"]: bool((row.get("ai") or {}).get("family"))
            for _line, row in _json_lines(data) if "context_refs" not in row}


@dataclasses.dataclass(frozen=True)
class Difference:
    """What the cut ``after`` publishes that the cut ``before`` does not (counts and bytes)."""

    new_whole: int
    whole_was_context: int  # of them, posts the smaller cut published as an earlier post's text
    new_context: int
    context_by_origin: dict[str, int]  # LISTED, UNLISTED, SAMPLED, OTHER
    new_named: int
    new_stubs: int
    new_stubs_with_market: int
    new_charts: int
    new_chart_bytes: int
    over_limit_new: int
    over_limit_all: int
    files_bytes: int  # the whole part a real publish sends (the smaller cut's part included)
    posts_with_text: int
    posts_named: int
    items: int
    stubs: int
    charts: int
    chart_bytes: int


def difference(full: A.Bundle, scope: int | A.Scope, before: tuple[list[bytes], dict],
               after: tuple[list[bytes], dict]) -> Difference:
    """``before`` and ``after``: (the four files, the images) of the prefix's cut and of the
    scope's (``subset``). Every number is read off the two cuts; the bundle only says where a
    new earlier post comes from: an own post of a listed sequence beyond the prefix, of an
    unlisted one beyond it, a sampled post of no sequence, or other (a post with no form)."""
    first, listed = A.scope_parts(scope)
    (files0, media0), (files1, media1) = before, after
    p0, p1 = _posts(files0[3]), _posts(files1[3])

    def of(rows, kind):
        return {r for r, k in rows.items() if k == kind}

    whole0, ctx0, named0 = of(p0, "WHOLE"), of(p0, "CONTEXT"), of(p0, "NAMED")
    whole1, ctx1, named1 = of(p1, "WHOLE"), of(p1, "CONTEXT"), of(p1, "NAMED")
    place = {s["sequence_id"]: n for n, s in enumerate(full.sequences, 1)}
    beyond = {s for s, n in place.items() if n > (first or 0)}
    listed_beyond = beyond & set(listed)
    forms_of: dict[str, set] = {}  # post ref -> the sequences of the forms it carries (None: none)
    for item in full.items.values():
        forms_of.setdefault(item["post_ref"], set()).add(item["sequence_id"])
    history = {r for s in full.sequences if s["sequence_id"] in listed_beyond
               for r in s["post_refs"]}

    def origin(ref: str) -> str:
        """A new earlier post carries no offered form: it carries a form of an unlisted sequence
        beyond the prefix (the case that matters: that sequence's own post leaves), else a sampled
        form of no sequence, else it is a post of a listed sequence's history, else other."""
        o = forms_of.get(ref, set())
        return ("UNLISTED" if o & (beyond - listed_beyond) else "SAMPLED" if None in o
                else "LISTED" if ref in history else "OTHER")

    new_ctx = ctx1 - ctx0 - whole0
    by_origin = {k: 0 for k in ("LISTED", "UNLISTED", "SAMPLED", "OTHER")}
    for ref in new_ctx:
        by_origin[origin(ref)] += 1
    s0, s1 = _stubs(files0[2]), _stubs(files1[2])
    new_stubs = set(s1) - set(s0)
    new_img = set(media1) - set(media0)
    return Difference(
        new_whole=len(whole1 - whole0), whole_was_context=len((whole1 - whole0) & ctx0),
        new_context=len(new_ctx), context_by_origin=by_origin,
        new_named=len(named1 - named0 - ctx0 - whole0), new_stubs=len(new_stubs),
        new_stubs_with_market=sum(s1[i] for i in new_stubs), new_charts=len(new_img),
        new_chart_bytes=sum(len(media1[n]) for n in new_img),
        over_limit_new=sum(len(media1[n]) > MAX_MEDIA_BYTES for n in new_img),
        over_limit_all=sum(len(d) > MAX_MEDIA_BYTES for d in media1.values()),
        files_bytes=sum(map(len, files1)), posts_with_text=len(whole1 | ctx1),
        posts_named=len(named1), items=len(_json_lines(files1[2])), stubs=len(s1),
        charts=len(media1), chart_bytes=sum(map(len, media1.values())))


def listed_counts(full: A.Bundle, scope: A.Scope) -> tuple[int, int, int, int]:
    """(listed sequences beyond the prefix that are CHECK, DESIGN or of no set, listed ids inside
    the prefix) of a scope, by the local bundle's ``set`` (which is never published)."""
    first, listed = scope.first, scope.listed
    by_id = {s["sequence_id"]: (n, s["set"]) for n, s in enumerate(full.sequences, 1)}
    beyond = [by_id[s][1] for s in listed if by_id[s][0] > first]
    return (beyond.count("CHECK"), beyond.count("DESIGN"),
            len(beyond) - beyond.count("CHECK") - beyond.count("DESIGN"), len(listed) - len(beyond))


def transfer_lines(full: A.Bundle, scope: A.Scope, before: tuple[list[bytes], dict],
                   after: tuple[list[bytes], dict]) -> list[str]:
    """The lines the operator tool and the workspace tool print for a list: counts, bytes and
    digests only (never an id, a ref or a name)."""
    first = scope.first
    d = difference(full, scope, before, after)
    place = {s["sequence_id"]: n for n, s in enumerate(full.sequences, 1)}
    beyond = {s for s in scope.listed if place[s] > first}
    prefix = [i for _sid, items in A.ordered(full, first) for i in items]
    forms = [i for i in full.items.values() if i["sequence_id"] in beyond]
    check, design, other, inside = listed_counts(full, scope)
    prefix_posts = {i["post_ref"] for i in prefix}
    o = d.context_by_origin
    refusal = store_refusal(*after)
    valid = f"REFUSED {refusal}" if refusal else "PASS"
    return [
        (f"offered: the first {min(first, len(full.sequences))} sequence(s), {len(prefix)} "
         f"form(s); listed {len(beyond)} sequence(s) beyond them, {len(forms)} form(s); listed "
         f"ids inside the first {first}, offered once: {inside}"),
        (f"listed sequences by set: CHECK {check} | DESIGN {design} | no set {other} | inside the "
         f"first {first} {inside}"),
        (f"listed forms on a post with a form of the first {first} (no blind step once that form "
         f"was revealed): {sum(i['post_ref'] in prefix_posts for i in forms)}"),
        (f"would leave the Mac beyond the publication of the first {first}: new posts (whole) "
         f"{d.new_whole}, of them published before as an earlier post's text "
         f"{d.whole_was_context} | new context posts (time and text) {d.new_context} | new "
         f"charts {d.new_charts}, {d.new_chart_bytes} bytes"),
        (f"  new context posts by origin: own posts of the listed sequences' earlier history "
         f"{o['LISTED']} | own posts of unlisted sequences beyond the first {first} "
         f"{o['UNLISTED']} | sampled posts of no sequence {o['SAMPLED']} | other {o['OTHER']}"),
        (f"  new named-only posts (a reply's or a quote's target: its id, no text) {d.new_named} | "
         f"new stubs (an unlisted form's place on a listed form's post) {d.new_stubs}, of them "
         f"with a market code {d.new_stubs_with_market}"),
        (f"  charts over the store's limit of {MAX_MEDIA_BYTES} bytes: new {d.over_limit_new} | "
         f"in the whole publication {d.over_limit_all}"),
        (f"a real publish re-sends the whole part, the first {first}'s included: files "
         f"{d.files_bytes} bytes | posts with text {d.posts_with_text}, named only "
         f"{d.posts_named} | items {d.items}, of them stubs {d.stubs} | charts {d.charts}, "
         f"{d.chart_bytes} bytes"),
        f"store-side validation (the checks of AdminStore.publish_bundle, no database): {valid}",
        f"cut digest with the list: {digest(*after)}",
        f"cut digest of the first {first} alone: {digest(*before)}",
    ]
