"""An INVENTED adjudication folder for rehearsing the raise from a prefix scope to "the first N
sequences plus an explicit list" (docs/HOSTED_REVIEWER.md, "Listed sequences"), on a preview
database or offline.

    PYTHONPATH=src python scripts/hosted_listed_rehearsal_folder.py DIR

DIR (new, empty, outside the repository) receives the demo bundle (it stays demonstration data)
rearranged, and the reviewers file of ``hosted_rehearsal_folder.py`` (the local approver, two
remote reviewers, the owner's local reviewer identity) at ``scope_sequences = 5``:

* the first 5 sequences in review order (the prefix) are FINISHED by REMOTE-1 and by
  OWNER-REVIEWER; two of their forms were read differently by the two; the approver accepted one
  of those and left the other undecided (the finished forms and the undecided ones, in small);
* beyond the prefix CHECK and DESIGN sequences alternate; the CHECK ones are the explicit list;
* four two-form posts are split between two sequences: s14 (form a in the prefix, form b
  listed: it enters with no blind step), s22 (both forms listed, in two sequences: blind-first
  holds across them), s24 (form a listed, form b in an unlisted DESIGN sequence after it: a stub
  without a market code), s29 (form a in an unlisted DESIGN sequence BEFORE the listed form b: a
  stub that carries its market code);
* the listed form s06a also shows, as earlier posts, the own post of an unlisted DESIGN sequence
  (s04) and a sampled post of no sequence (p09); its post quotes s07 (an unlisted sequence's post:
  published by its id only);
* invented charts on a listed post (s06), a prefix post (s01) and an unlisted one (p01, already);
* ``DIR/listed_sequences.toml`` (0600) holds the one line ``additional_sequences = [...]``: every
  CHECK sequence beyond the prefix, in review order (what ``eval_tools/untouched_check_ids.py``
  writes for the real folder).

It prints what ``parity`` must say per identity before the raise and after it
(``<ALIAS>: completed n of m; next <form> <state>``). Every word, address and price is invented.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "hosted"))

SCOPE = 5
REVIEWERS_AT = "scope_sequences = 40"  # the line of hosted_rehearsal_folder.REVIEWERS replaced
SPLIT = {"s14b": "scs14x", "s22b": "scs22x", "s24b": "scs24x", "s29b": "scs29x"}  # form -> sequence
PREFIX = ["scs01", "scs02", "scs03", "scs05", "scs14"]
BEYOND = [("scs04", "DESIGN"), ("scs06", "CHECK"), ("scs07", "DESIGN"), ("scs14x", "CHECK"),
          ("scs08", "DESIGN"), ("scs22", "CHECK"), ("scs09", "DESIGN"), ("scs22x", "CHECK"),
          ("scs10", "DESIGN"), ("scs24", "CHECK"), ("scs24x", "DESIGN"), ("scs29x", "CHECK")]
PREFIX_SETS = {"scs02": "CHECK", "scs05": "CHECK"}  # the others of the prefix: DESIGN
CHART = "chart-s06.png"  # on a listed post
PREFIX_CHART = "chart-s01.png"  # on a prefix post
LIST_FILE = "listed_sequences.toml"
ALIASES = (("REMOTE-1", "reviewer@example.invalid"), ("REMOTE-2", "remote@example.invalid"),
           ("OWNER-REVIEWER", "Owner.Reviewer"))


def _module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _rows(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def _new_file(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def _rearrange(demo, base: Path) -> list[str]:
    """The bundle rearranged as the module text says; returns the listed ids in review order."""
    b = base / "bundle"
    seqs, items, posts = (_rows(b / n) for n in ("sequences.jsonl", "items.jsonl",
                                                 "posts.jsonl"))
    by_id = {s["sequence_id"]: s for s in seqs}
    for item_id, sid in SPLIT.items():
        item = next(i for i in items if i["item_id"] == item_id)
        item["sequence_id"] = sid
        by_id[sid] = {"sequence_id": sid, "set": "DESIGN", "post_refs": [item["post_ref"]],
                      "review_order": 0}
    sets = {**{s: "DESIGN" for s in by_id}, **PREFIX_SETS, **dict(BEYOND)}
    named = PREFIX + [sid for sid, _ in BEYOND]
    rest = [s["sequence_id"] for s in sorted(seqs, key=lambda s: s["review_order"])
            if s["sequence_id"] not in named]
    order = named + rest
    for n, sid in enumerate(order, 1):
        by_id[sid].update(review_order=n, set=sets[sid])
    for item in items:
        if item["sequence_id"] is not None:
            item["set"] = sets[item["sequence_id"]]
        if item["item_id"] == "s06a":  # earlier posts: an unlisted sequence's own post, a sampled one
            item["context_refs"] = [*item["context_refs"], "s04", "p09"]
    charts = {"s06": (CHART, demo._png() + b"an invented chart of a listed post"),
              "s01": (PREFIX_CHART, demo._png() + b"an invented chart of a prefix post")}
    for post in posts:
        if post["post_ref"] in charts:
            post["media"] = [charts[post["post_ref"]][0]]
        if post["post_ref"] == "s06":
            post["quotes"] = "s07"  # a listed post quotes an unlisted sequence's post
    files = {"posts.jsonl": demo._jsonl(posts), "items.jsonl": demo._jsonl(items),
             "sequences.jsonl": demo._jsonl(sorted(by_id.values(),
                                                   key=lambda s: s["review_order"])),
             "media/chart-p01.png": (b / "media" / "chart-p01.png").read_bytes(),
             **{f"media/{name}": data for name, data in charts.values()}}
    manifest = json.loads((b / "manifest.json").read_text(encoding="utf-8"))
    manifest["bundle_id"] = demo.bundle_digest(files)
    for name in ("posts.jsonl", "items.jsonl", "sequences.jsonl"):
        (b / name).write_bytes(files[name])  # existing files: mode 0600 kept
    for name, data in charts.values():
        _new_file(b / "media" / name, data)
    (b / "manifest.json").write_bytes(json.dumps(manifest, indent=1).encode("utf-8") + b"\n")
    return [sid for sid in order[SCOPE:] if sets[sid] == "CHECK"]


def expected_lines(bundle, reviewers, records, session_of, scope) -> dict[str, str]:
    """{alias: the line ``parity`` prints} for sessions of ``scope``."""
    import dataclasses

    from reviewer_web import forms as F

    from tradingbot.runtime import adjudication as A

    out = {}
    for alias, login in ALIASES:
        who = dataclasses.replace(session_of(login), scope=scope)
        own = [r for r in records if (r.get("annotator") or {}).get("login") == who.login]
        home = own + [r for r in records if r.get("phase") == A.APPROVAL]
        done = A.progress(bundle, own, who)
        step = F.next_step(bundle, who, home)
        state = F.step_state(bundle, who, home, step) if step else "nothing due"
        out[alias] = f"{alias}: completed {done.done} of {done.total}; next {step or '-'} {state}"
    return out


def write(directory: Path) -> dict:
    """Write the folder; return {"listed": [ids], "before": {alias: line}, "after": {...},
    "differing": [form ids], "undecided": [form ids]}."""
    from tradingbot.runtime import adjudication as A
    from tradingbot.runtime import adjudication_rubric as R

    demo = _module("adjudication_demo_bundle_listed", REPO / "scripts" / "adjudication_demo_bundle.py")
    seeding = _module("hosted_acceptance_seed_listed", REPO / "scripts" / "hosted_acceptance_seed.py")
    rehearsal = _module("hosted_rehearsal_folder_listed", REPO / "scripts" / "hosted_rehearsal_folder.py")
    base = demo.write_demo(directory)
    listed = _rearrange(demo, base)
    (base / "reviewers.toml").write_text(  # keeps the file's mode, 0600
        rehearsal.REVIEWERS.replace(REVIEWERS_AT, f"scope_sequences = {SCOPE}"))
    reviewers = A.load_reviewers(base / "reviewers.toml")
    bundle = A.load_bundle(base / "bundle", A.FULL)

    def session(login: str) -> A.Session:
        e = reviewers.entries[login.casefold()]
        return A.Session(e.login, e.name, e.role, e.access, False, reviewers.scope)

    one, owner, approver = (session("reviewer@example.invalid"), session("Owner.Reviewer"),
                            session("Approver.Local"))

    def save(who: A.Session, item_id: str, *, after: bool, differ: bool = False) -> dict:
        records = A.read_annotations(base).records
        reading, verdicts, form = seeding._reading(bundle, item_id, after=after)
        if differ:  # another valid answer to a mapping question
            asked = [f for f in R.MAPPING_FIELDS if reading.get(f) == "YES"]
            reading[asked[0]] = "NO"
        item = bundle.items[item_id]
        _done, checks, _ctx = A.check_reading(
            bundle, item, A.clean_reading(reading, item, bundle), revealed=after,
            records=records, login=who.login, flags=form["flags"],
            confidence=form["confidence"], notes=form["notes"])
        ind = A.latest_own_reading([r for r in records if r["phase"] == A.INDEPENDENT],
                                   item_id, bundle, who.login)
        return A.append_annotation(
            base, bundle, who, item_id=item_id,
            phase=A.AFTER_REVEAL if after else A.INDEPENDENT, blind=True, reading=reading,
            field_verdicts=verdicts, flags=form["flags"], confidence=form["confidence"],
            notes=form["notes"], refers_to=ind["seq"] if after else None,
            acknowledged_warnings=checks.warnings)

    def finish(who: A.Session, item_id: str, *, differ: bool = False) -> dict:
        save(who, item_id, after=False)
        A.mark_system_shown(base, bundle, who, item_id)
        return save(who, item_id, after=True, differ=differ)

    prefix = [i["item_id"] for _sid, items in A.ordered(bundle, SCOPE) for i in items]
    differing = prefix[1:3]  # read differently by the owner's identity
    kept = {}
    for item_id in prefix:
        kept[item_id] = finish(one, item_id)
        finish(owner, item_id, differ=item_id in differing)
    accepted = differing[0]  # the approver decided one; the other stays undecided
    A.append_annotation(base, bundle, approver, item_id=accepted, phase=A.APPROVAL, blind=False,
                        reading={}, refers_to=kept[accepted]["seq"], outcome="ACCEPT")
    _new_file(base / LIST_FILE, ("additional_sequences = [\n" + "".join(
        f'    "{sid}",\n' for sid in listed) + "]\n").encode("ascii"))
    records = A.read_annotations(base).records
    return {"listed": listed, "differing": differing, "undecided": differing[1:],
            "before": expected_lines(bundle, reviewers, records, session, SCOPE),
            "after": expected_lines(bundle, reviewers, records, session,
                                    A.scope_of(SCOPE, listed))}


def main(argv=None) -> int:
    args = (argv if argv is not None else sys.argv[1:])
    if len(args) != 1:
        print("usage: hosted_listed_rehearsal_folder.py DIR", file=sys.stderr)
        return 2
    found = write(Path(args[0]).expanduser())
    print("what parity must print BEFORE the raise (scope 5):")
    for line in found["before"].values():
        print(f"  {line}")
    print(f"listed sequences in {LIST_FILE}: {len(found['listed'])}; AFTER the raise:")
    for line in found["after"].values():
        print(f"  {line}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
