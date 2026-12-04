"""Round 4 of the explicit list (orchestration/reviews/api/explicit-list/reply_4.md), the parts that
need none of the site's packages, on the invented rehearsal folder
(``scripts/hosted_listed_rehearsal_folder.py``): the CHECK allow-list by an explicit attribute (a
bundle that carries sets, whatever built it); the freeze closed without a reviewers file; the
freeze's override recorded in the frozen version's manifest. The RESTRICTED-load paths of
``sync-reviewers`` and ``verify``: ``tests/test_hosted_listed_round4.py``."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from test_adjudication_listed_guard import ONE, OWNER, finish, paste
from test_adjudication_listed_guard import save as save_as
from test_adjudication_round3 import FOLDER, freeze

from tradingbot.runtime import adjudication as A


@pytest.fixture
def folder(tmp_path):
    base = tmp_path / "adjudication"
    return base, FOLDER.write(base)


# ------------------------------------------------------------------ 1. carries_sets


def test_a_bundle_carries_sets_by_its_sequences_file_whatever_built_it(folder):
    """The allow-list follows the data, not the folder: a local bundle built from its BYTES
    (``root`` None) carries sets and refuses a listed id of no set; a publication's files name no
    set and carry none."""
    hosted = str(Path(__file__).resolve().parents[1] / "hosted")  # the cut: pure, no site package
    if hosted not in sys.path:
        sys.path.insert(0, hosted)
    from reviewer_web import cut as C

    base, info = folder
    raw = [(base / "bundle" / n).read_bytes() for n in ("manifest.json", "sequences.jsonl",
                                                         "items.jsonl")]
    local = A.bundle_from_bytes(*raw, None, access=A.RESTRICTED)
    assert local.root is None and local.carries_sets
    assert A.load_bundle(base / "bundle", A.RESTRICTED).carries_sets
    scope = A.scope_of(5, info["listed"])
    lines = [json.loads(x) for x in raw[1].decode().splitlines()]
    no_set = "".join(json.dumps({k: v for k, v in r.items() if k != "set" or
                                 r["sequence_id"] != "scs06"}) + "\n" for r in lines).encode()
    with pytest.raises(A.AdjudicationError, match="^LISTED_SEQUENCE_NOT_CHECK$"):
        A.ordered(A.bundle_from_bytes(raw[0], no_set, raw[2], None, access=A.RESTRICTED),
                  scope)
    _full, files, _media = C.subset(base, scope)
    published = A.bundle_from_bytes(*files, access=A.FULL)
    assert not published.carries_sets and A.ordered(published, scope)


def test_a_local_folder_whose_sequences_name_no_set_refuses_every_listed_id(folder):
    """Review reply_6 point 2: a sequences file with no ``set`` key on any row does not carry
    sets, but a bundle LOADED FROM ITS FOLDER is the local one: every listed id is refused
    (LISTED_SEQUENCE_NOT_CHECK), a DESIGN one included (its set reads as none). The same bytes
    built as a publication's still pass."""
    base, info = folder
    path = base / "bundle" / "sequences.jsonl"
    path.write_text("".join(json.dumps({k: v for k, v in json.loads(x).items() if k != "set"})
                            + "\n" for x in path.read_text().splitlines()))
    manifest = base / "bundle" / "manifest.json"
    held = json.loads(manifest.read_text())
    held["bundle_id"] = A.bundle_digest(base / "bundle")
    manifest.write_text(json.dumps(held))
    local = A.load_bundle(base / "bundle", A.RESTRICTED)
    assert not local.carries_sets and local.root is not None
    for listed in (info["listed"], ["scs04"]):  # CHECK ones, and a DESIGN one
        with pytest.raises(A.AdjudicationError, match="^LISTED_SEQUENCE_NOT_CHECK$"):
            A.ordered(local, A.scope_of(5, listed))
    raw = [(base / "bundle" / n).read_bytes() for n in ("manifest.json", "sequences.jsonl",
                                                         "items.jsonl")]
    published = A.bundle_from_bytes(*raw, None, access=A.RESTRICTED)
    assert A.ordered(published, A.scope_of(5, info["listed"]))  # a publication's shape: passes


# ------------------------------------------------------------------ 2. the freeze, closed


def test_the_freeze_refuses_without_a_reviewers_file_while_the_log_holds_records(folder,
                                                                                tmp_path):
    base, info = folder
    paste(base, info["listed"])
    finish(base, ONE, "s06a")
    os.remove(base / "reviewers.toml")  # a copied folder without the file
    assert freeze("freeze", "--dir", base) == (2, "", "refused: FREEZE_WITHOUT_A_REVIEWERS_FILE\n")
    assert not (base / "versions").exists()  # nothing written
    code, out, _err = freeze("freeze", "--dir", base, "--reveal-listed")
    assert code == 0 and out.startswith("frozen ground_truth_v1.jsonl: ")
    manifest = json.loads((base / "versions" / "ground_truth_v1.manifest.json").read_text())
    assert (manifest["reveal_listed"], manifest["listed_forms_revealed"]) == (True, None)
    # A folder whose log holds no record: nothing to reveal, frozen as before.
    empty = tmp_path / "empty"
    FOLDER._module("adjudication_demo_bundle_r4", FOLDER.REPO / "scripts" /
                   "adjudication_demo_bundle.py").write_demo(empty)
    os.remove(empty / "reviewers.toml")
    assert freeze("freeze", "--dir", empty)[0] == 0


def test_the_freeze_refuses_after_a_lowering_while_readings_stay_hidden(folder):
    """Review reply_6 point 3: the freeze's set is every form OUTSIDE the first
    ``scope_sequences`` that the owner has not read after the reveal and that carries another
    login's record, whatever the list is now. Its smallest case (the list pasted, REMOTE-1 reads
    s06a, the list removed: the documented undo) and each clause."""
    base, info = folder
    path = base / "reviewers.toml"
    original = path.read_text()

    def unread() -> set:
        return set(A.unread_beyond_the_prefix(base, A.load_bundle(base / "bundle", A.RESTRICTED),
                                              A.read_annotations(base).records))

    paste(base, info["listed"])
    finish(base, ONE, "s06a")
    path.write_text(original)  # the undo: the line removed
    assert unread() == {"s06a"}
    assert freeze("freeze", "--dir", base) == (2, "", "refused: FREEZE_WOULD_REVEAL_LISTED\n")
    assert not (base / "versions").exists()
    paste(base, [sid for sid in info["listed"] if sid != "scs06"])  # a shortened list
    assert unread() == {"s06a"} and freeze("freeze", "--dir", base)[0] == 2
    assert freeze("freeze", "--dir", base, "--reveal-listed")[0] == 0
    manifest = json.loads((base / "versions" / "ground_truth_v1.manifest.json").read_text())
    assert (manifest["reveal_listed"], manifest["listed_forms_revealed"]) == (True, 1)
    # Another login's record only: the owner's own reading beyond the prefix is never a reason.
    save_as(base, OWNER, "s22a", after=False)
    assert unread() == {"s06a"}
    # Read by the owner after the reveal: no longer hidden from him.
    path.write_text(original)
    paste(base, info["listed"])
    save_as(base, OWNER, "s06a", after=False)
    save_as(base, OWNER, "s06a", after=True)
    path.write_text(original)
    assert unread() == set() and freeze("freeze", "--dir", base)[0] == 0
    # Outside the first N only: inside a larger first N the page shows the form to him.
    path.write_text(original.replace("scope_sequences = 5", "scope_sequences = 6"))
    finish(base, ONE, "s04a")  # the sixth sequence's form (an unlisted DESIGN one)
    assert unread() == set()
    path.write_text(original)
    assert unread() == {"s04a"} and freeze("freeze", "--dir", base)[0] == 2


# ------------------------------------------------------------------ 3. the override's mark


def test_the_override_leaves_its_mark_in_the_manifest(folder):
    base, info = folder
    paste(base, info["listed"])

    def last_manifest() -> dict:
        names = sorted((base / "versions").glob("ground_truth_v*.manifest.json"),
                       key=lambda p: int(p.name.split("_v")[1].split(".")[0]))
        return json.loads(names[-1].read_text())

    assert freeze("freeze", "--dir", base)[0] == 0
    assert (last_manifest()["reveal_listed"], last_manifest()["listed_forms_revealed"]) == (
        False, 0)
    finish(base, ONE, "s06a", "s24a")  # two listed forms hidden from the owner, read by REMOTE-1
    assert freeze("freeze", "--dir", base)[0] == 2
    assert freeze("freeze", "--dir", base, "--reveal-listed")[0] == 0
    held = last_manifest()
    assert (held["reveal_listed"], held["listed_forms_revealed"]) == (True, 2)  # never which
    assert "s06a" not in json.dumps(held) and "s24a" not in json.dumps(held)
    save_as(base, OWNER, "s06a", after=False)
    save_as(base, OWNER, "s06a", after=True)  # the owner has read one of them
    assert freeze("freeze", "--dir", base, "--reveal-listed")[0] == 0
    assert last_manifest()["listed_forms_revealed"] == 1
    assert all(good for _name, good in A.verify_versions(base))  # the manifests' own checks
