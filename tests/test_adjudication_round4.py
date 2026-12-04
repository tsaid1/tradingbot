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
