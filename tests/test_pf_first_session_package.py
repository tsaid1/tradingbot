"""paper-portfolio-1: the first session's package, versioned under docs/, says the review's eight points."""
# One line only: tests/_decision_corpus.py reads every string literal of a test module as a post.
#
# The review's round 6, section 5: the package must (1) require no execution in the route's
# contract earlier the same day, on every campaign day; (2) show that TWS reports a manual
# execution to this client BEFORE the campaign, in another contract, read with the service
# stopped, with the master client id's way out; (3) show that a TWS edit keeps the order's identity
# before any hand action relies on it, under the HALT, on the target alone; (4) make the refused
# close "observed if it happens; proven on the fake"; (5) name the read-only command that prints
# every item's evidence; (6) give item 4 the minimums the approval names and real stop conditions;
# (7) complete the stop list with his four alerts; (8) be versioned, named by its digest; plus the
# not-forceable list. Plain text checks; no SDK.
from __future__ import annotations

import re
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "docs" / "FIRST_SESSION_PACKAGE.md"


def _text() -> str:
    return " ".join(PACKAGE.read_text().split())


def test_the_package_is_versioned_and_named_by_its_digest():
    assert PACKAGE.is_file()
    assert "shasum -a 256 docs/FIRST_SESSION_PACKAGE.md" in _text()


def test_the_package_says_the_reviewer_s_eight_points():
    text = _text()
    for words in (
            "NO EXECUTION IN THE ROUTE'S CONTRACT EARLIER THE SAME DAY",  # (1)
            "Before EVERY campaign day",
            "This must be shown **before the campaign**, never in the campaign's contract",  # (2)
            "in a contract the campaign does not trade", "with the service stopped",
            "\"Master API client ID\"",
            "set the HALT", "the TARGET of one held idea alone",  # (3)
            "Read the listing back before the stop is touched",
            "observed if it happens, proven on the fake",  # (4)
            "scripts/paper_portfolio_count.py --state-dir <runtime state dir> --evidence",  # (5)
            "the minimum room and the minimum slack that count as shown",  # (6)
            "any record's room or slack is below the minimum your approval names",
            "`PORTFOLIO:SELLS_EXCEED_POSITION`", "`PORTFOLIO:RUNAWAY_PROTECTION`",  # (7)
            "`PORTFOLIO:ALLOCATION_NOT_JOURNALED`",
            "any `PORTFOLIO:SALE_BY_HAND` you did not cause",
            "Not forceable: record them if they happen", "A part-filled close",
            "An execution correction", "The floor's stop placed again"):
        assert words in text, words


def test_the_identity_item_comes_before_the_hand_sale_it_protects():
    text = _text()
    identity = text.index("### 12. An edit in TWS keeps the order's identity")
    sale = text.index("### 13. A sale by hand, attributed the same day")
    reporting = text.index("### B1. TWS reports a manual execution to this order client")
    assert reporting < identity < sale


def test_the_package_holds_no_private_path_and_no_placeholder():
    raw = PACKAGE.read_text()
    for bad in ("/Users/", "~/", "Dropbox", "TODO", "TBD", "XXX", "FILL IN"):
        assert bad not in raw, bad


def test_no_market_is_named_beside_two_numbers_in_one_sentence():
    for sentence in re.split(r"(?<=[.;:])\s", _text()):
        if "TLT" in sentence:
            assert len(re.findall(r"\d+", sentence)) < 2, sentence
