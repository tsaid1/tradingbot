"""NEGATED EXITS (tkl_interpreter.py), THE RISK DIRECTION: the rule never makes the product act where it did not.

Over every recorded interpreter input of main's whole test suite (fixtures/interpreter_hold/negated_exit_corpus.json.gz:
7,820 inputs, recorded on main c8df521 before the rule, less 98 whose post or book coincided with protected wording
in the publication scans) and every invented fixture post (each fixture sequence
replayed with the publisher's book as it stood without the rule), each post is read with the rule and with the
rule switched off (tests/_negated_exit_rule.py; switched off, every recorded input reads exactly as main did).
An action that reaches the gateway as an instruction it may execute (current, not NO_TRADE, no ambiguity, and no
ambiguity in its atomic group) with the rule must be one that did so without it: the same action of the same clause,
with the same market, side, prices, fraction and idea, in the same atomic group. So the rule never opens, adds,
changes a stop or exits where main held, read no action or read another action (it may only read less), except
the ALLOWED sentences below, each the publisher's own stated instruction, with its reason.

The corpus file is compressed, so a line-based scan of a diff does not see it: before any publication its EXPANDED
text (json.dumps(json.loads(gzip.open(path).read()), indent=1, ensure_ascii=False)) must be scanned. Its shape and
bytes are pinned below (CORPUS_SHAPE, CORPUS_SHA256): a regenerated file fails loudly until it is scanned again.
"""

from __future__ import annotations

import copy
import functools
import gzip
import hashlib
import json
from pathlib import Path

from _negated_exit_rule import negated_exit_rule_off

from tradingbot import interpreter_hold_eval as ev
from tradingbot.event_models import Timing
from tradingbot.models import Action, PositionSide
from tradingbot.runtime.store import context_from_json
from tradingbot.source_events import SourcePost
from tradingbot.tkl_interpreter import (
    ConfirmedIdea,
    InterpretedPost,
    LexiconExtension,
    TklInterpreter,
    group_linked_actions,
)

ROOT = Path(__file__).resolve().parents[1]
CORPUS = ROOT / "fixtures" / "interpreter_hold" / "negated_exit_corpus.json.gz"
# The corpus as scanned for publication: its top-level keys and counts, and the SHA-256 of the file's bytes (gzip
# with mtime 0, so the same content gives the same bytes). A regeneration that brings entries back fails here.
CORPUS_SHAPE = {"_note": 1, "contexts": 282, "held": 20, "inputs": 7820, "lexicons": 2, "posts": 6827}
CORPUS_SHA256 = "4b8b35d80d8eb8ee3836c517096354d53be7947ab35e5f1761a7645d2d6292f1"

# Each sentence whose reading may act where main's did not, the action it may take, and why. Every one is the
# publisher's plainly stated stop change or exit of his own position, with no price of its own; none opens or
# adds, none loosens a stop. (The reviewer of 8a1f4ac expected c539, c542, c544 and c545; c542, I04 and I05 are
# not here because main executed the same action too, in a group the gateway accepted.) Every other difference
# fails the test.
ALLOWED = {
    "$TLT: We are not closing, raising our stop to $87.00.": (
        {"MODIFY"}, ("c539: the long's stop is raised (tightened); main read a false close beside it and the "
                     "gateway held both in their atomic group")),
    "$TLT: Not stopped out but out of $TLT anyway.": (
        {"CLOSE"}, "c544: the publisher says he is out of $TLT; main read only the stop-out report and reconciled"),
    "$TLT: Not adding, not trimming, closing the long.": (
        {"CLOSE"}, ("c545: the stated close; main read a false close beside it and the gateway held both in their "
                    "atomic group")),
    "$TLT: We are not exiting the whole long, just selling half.": (
        {"REDUCE"}, ("I46: the stated half; main read a false close before it and the gateway held both in their "
                     "atomic group")),
    "$TLT: Not taking profits yet. Target raised to $96.00.": (
        {"MODIFY"}, ("I11: the stated target raise; main's false close in the first sentence ended the idea, so the "
                     "change failed")),
    "$TLT: We are not covering the short. Lowering our stop to $90.00.": (
        {"MODIFY"}, "I50: the short's stop lowered (tightened); main's false cover ended the idea first"),
    "$TLT: We are not taking profits. New stop $87.00, new target $96.00.": (
        {"MODIFY"}, "I66: the long's stop raised (tightened) and the target moved; main's false close ended the idea first"),
}


def _acting(out: InterpretedPost) -> dict[str, str]:
    """The actions of ``out`` that the gateway may execute, by action id: the gateway's own order of work in a
    post (event_replay: each atomic group, or single action, in turn, all or nothing, on the ledger the earlier
    ones left). An action with an ambiguity is held, and so is its whole group; a CLOSE ends its idea, so a later
    action on that idea fails (REFERENCED_ACTIVE_IDEA_NOT_FOUND), and so does its whole group. Quotes, collars
    and sizes are the same with the rule and without it, and are not modelled."""
    actions = group_linked_actions(out).actions
    units: dict[str, list] = {}
    for a in actions:
        units.setdefault(f"atomic:{a.atomic_group}" if a.atomic_group else f"single:{a.action_id}", []).append(a)
    closed: set[str] = set()
    acting: dict[str, str] = {}
    for members in units.values():
        live = [m for m in members if m.action != Action.NO_TRADE and m.timing == Timing.CURRENT]
        if not live or any(m.ambiguities for m in live):
            continue
        staged, failed = set(closed), False
        for m in live:
            if m.idea_reference is not None and m.idea_reference in staged:
                failed = True
            elif m.action == Action.CLOSE and m.idea_reference is not None:
                staged.add(m.idea_reference)
        if failed:
            continue
        closed = staged
        for m in live:
            acting[m.action_id] = json.dumps(m.model_dump(mode="json", exclude={"atomic_group"}), sort_keys=True)
    return acting


def _differences(text: str, head: InterpretedPost, main: InterpretedPost) -> list[tuple[str, str]]:
    """(action, text) of each action the rule's reading may execute and the reading without it may not."""
    with_rule, without = _acting(head), _acting(main)
    return [(json.loads(sig)["action"], text) for aid, sig in with_rule.items() if without.get(aid) != sig]


@functools.cache
def _corpus() -> list[tuple]:
    blob = json.loads(gzip.decompress(CORPUS.read_bytes()))
    contexts = [context_from_json(c) for c in blob["contexts"]]
    lexicons = [LexiconExtension.model_validate(x) for x in blob["lexicons"]]
    held = [{k: ConfirmedIdea(side=PositionSide(v[0]), quantity=v[1], status=v[2], single_contract=v[3])
             for k, v in h.items()} for h in blob["held"]]
    return [(SourcePost.model_validate(blob["posts"][p]), contexts[c], lexicons[lx], hold, None if h is None else held[h])
            for p, c, lx, hold, h in blob["inputs"]]


def _read_corpus() -> list[InterpretedPost]:
    out = []
    for post, ctx, lexicon, hold, held in _corpus():
        it = TklInterpreter(context=copy.deepcopy(ctx), lexicon=lexicon, hold_possibly_not_own_entries=hold,
                            confirmed_positions=None if held is None else (lambda h=held: dict(h)))
        out.append(it.interpret(post))
    return out


def _fixture_sequences() -> dict[str, list[SourcePost]]:
    """Every invented fixture post, in sequences read with one publisher's book each (the builder's list):
    every SourcePost file and golden file of fixtures/, the 561 cases after their opener, the fresh jobs and
    the confirmed-position sequences after their opener, and SYNTHETIC_ONLY.json alone and after the long opener."""
    def order(p: SourcePost) -> tuple:
        return (p.available_at, p.revision, p.post_id)

    def job(context: str, texts: list[str]) -> list[SourcePost]:
        opener = ev.OPENERS.get(context)
        return [ev._post(f"9{i}", ev.CASE_OFFSET * i, t) for i, t in enumerate(([opener] if opener else []) + texts)]

    seqs: dict[str, list[SourcePost]] = {}
    for path in sorted((ROOT / "fixtures").rglob("*.jsonl")):
        try:
            posts = [SourcePost.model_validate(json.loads(line))
                     for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        except ValueError:   # a label file, not posts
            continue
        if posts:
            seqs[path.name] = sorted(posts, key=order)
    for path in sorted((ROOT / "fixtures").rglob("golden_*.json")):
        seqs[path.name] = sorted((SourcePost.model_validate(x)
                                  for x in json.loads(path.read_text(encoding="utf-8"))["posts"]), key=order)
    for c in ev.load_cases():
        seqs[f"cases:{c['id']}"] = job(c["context"], [c["text"]])
    for rel in ("interpreter_hold/fresh_jobs.json", "confirmed_positions/sequences_aa7a902.json"):
        for j in json.loads((ROOT / "fixtures" / rel).read_text(encoding="utf-8"))["jobs"]:
            seqs[f"{rel}:{j['id']}"] = job(j.get("context", "none"), [p["text"] if isinstance(p, dict) else p
                                                                        for p in j["posts"]])
    for i, x in enumerate(json.loads((ROOT / "fixtures" / "SYNTHETIC_ONLY.json").read_text(encoding="utf-8"))):
        for context in ("none", "long"):
            seqs[f"SYNTHETIC_ONLY:{i}:{context}"] = job(context, [x["text"]])
    return seqs


def _check(differences: list[tuple[str, str]]) -> list[tuple[str, str]]:
    return sorted({(action, text) for action, text in differences
                   if text not in ALLOWED or action not in ALLOWED[text][0]})


def test_the_corpus_is_the_one_scanned_for_publication():
    """Fails loudly when the corpus file is not byte for byte the one whose expanded text was scanned."""
    raw = CORPUS.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == CORPUS_SHA256, "the corpus changed: scan its EXPANDED text, then pin it"
    blob = json.loads(gzip.decompress(raw))
    assert {k: (1 if k == "_note" else len(v)) for k, v in blob.items()} == CORPUS_SHAPE
    assert "EXPANDED text" in blob["_note"] and "must be scanned" in blob["_note"]
    assert all(len(row) == 5 for row in blob["inputs"])
    assert {row[0] for row in blob["inputs"]} == set(range(CORPUS_SHAPE["posts"]))      # every entry used, none extra
    assert {row[1] for row in blob["inputs"]} == set(range(CORPUS_SHAPE["contexts"]))


def test_over_every_recorded_input_the_rule_never_acts_where_main_did_not():
    with_rule = _read_corpus()
    with negated_exit_rule_off():
        without = _read_corpus()
    assert len(with_rule) == len(without) == CORPUS_SHAPE["inputs"]
    differences = [d for (post, *_rest), head, main in zip(_corpus(), with_rule, without, strict=True)
                   for d in _differences(post.text, head, main)]
    assert _check(differences) == []
    # the allowed sentences are recorded inputs, and each still acts where main did not (the list is not stale)
    assert {text for _action, text in differences} == set(ALLOWED)


def test_over_every_invented_fixture_post_the_rule_never_acts_where_main_did_not():
    seqs = _fixture_sequences()
    assert sum(len(s) for s in seqs.values()) >= 1600
    books: list[tuple[SourcePost, object, InterpretedPost]] = []
    with negated_exit_rule_off():   # the publisher's book as main kept it, post by post
        for posts in seqs.values():
            it = TklInterpreter()
            for post in posts:
                before = copy.deepcopy(it.context)
                out = it.interpret(post)
                books.append((post, before, out))
                it.observe(post, out)
    differences = []
    for post, before, main in books:
        head = TklInterpreter(context=copy.deepcopy(before)).interpret(post)
        differences += _differences(post.text, head, main)
    assert _check(differences) == []


def test_the_property_sees_a_release():
    """The comparison is not blind: the same post read through a stand-in for the rule that releases an
    addition (8a1f4ac's reading of c543, an ADD with no ambiguity) is a difference the test reports."""
    post = ev._post("9001", 60, "$TLT: Not trimming but adding to the long at $89.00.")
    it = TklInterpreter()
    it.ingest(ev._post("9000", 0, ev.OPENERS["long"]))
    head = it.interpret(post)
    released = head.model_copy(deep=True)
    for c in released.classifications:
        c.ambiguities = []
    released = released.model_copy(update={"parsed": released.parsed.model_copy(update={"actions": [
        a.model_copy(update={"ambiguities": []}) for a in released.parsed.actions]})})
    with negated_exit_rule_off():
        main = it.interpret(post)
    assert _differences(post.text, head, main) == []                         # held: nothing new acts
    assert _check(_differences(post.text, released, main)) == [("ADD", post.text)]


def test_the_sentence_rule_always_gets_one_mark_per_reading(monkeypatch):
    """_hold_sentence_partners zips the readings with their marks (strict=True). _classify appends a reading
    and its mark together, and nothing else appends to either before the rule runs; over every recorded
    input and every invented fixture post the two lists always have the same length, so it cannot raise."""
    import tradingbot.tkl_interpreter as TI
    lengths: list[tuple[int, int]] = []
    original = TI._hold_sentence_partners

    def recording(out, marks, *diverted):
        lengths.append((len(out), len(marks)))
        return original(out, marks, *diverted)

    monkeypatch.setattr(TI, "_hold_sentence_partners", recording)
    _read_corpus()
    for posts in _fixture_sequences().values():
        it = TklInterpreter()
        for post in posts:
            it.ingest(post)
    assert len(lengths) > 9000 and all(a == b for a, b in lengths)
    assert sum(1 for a, _b in lengths if a) > 9000   # readings were there to pair
