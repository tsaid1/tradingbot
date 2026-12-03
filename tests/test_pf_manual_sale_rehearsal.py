"""paper-portfolio-1: the rehearsal of a sale by hand, every row checked (DECIDED 94, PF3)."""
# One line only: tests/_decision_corpus.py reads every string literal of a test module as a post.
#
# tests/pf_hand_rehearsal.py on the fake broker (tests' timings): two ideas hold the contract; under
# the paper HALT a partial sale by hand of one, its attribution, the HALT removed with the process
# stopping between the core's write and the journal's; the same request again; a full sale of the
# rest; the count; and the three wrong orders as short runs. After every step the ledger, the
# position the campaign journal implies and the broker's position are compared, side by side.
from __future__ import annotations

import pytest

pytest.importorskip("ibapi")

import pf_hand_rehearsal as R

from tradingbot.runtime import portfolio as RP


def test_the_main_run(tmp_path):
    rows, count = R.main_run(tmp_path)
    by = {r["step"].strip(): r for r in rows}
    first = rows[0]
    held_b = first["ledger"]["B"]
    for r in rows:  # the bot never lets its sales exceed the position in the main run
        assert r["excess"] == 0, r
    # under the HALT: nothing applied, the broker lower than the ledger and the journal
    sold = by[f"3. he sells {R.SOLD} of B by hand"]
    assert sold["paper_halt"] and sold["ledger_total"] == sold["journal_implied"] \
        == sold["broker"] + R.SOLD
    # the first cycle stopped after the core's write: the ledger moved, the journal not yet
    crash = by["5. HALT removed; the first cycle stops after the core's write"]
    assert crash["ledger_total"] == crash["broker"] == crash["journal_implied"] - R.SOLD
    assert crash["journal_allocations"] == 0
    for label in ("restart: the journal's record written (a repair)", "one cycle later",
                  "6. the same request again"):
        r = by[label]
        assert r["ledger_total"] == r["journal_implied"] == r["broker"], r
        assert r["ledger"]["B"] == held_b - R.SOLD and r["stops"]["B"] == held_b - R.SOLD
        assert r["journal_allocations"] == 1 and not r["exposure_halt"], r
    assert by["6. the same request again"]["requests"] == ["APPLIED", "REFUSED"]
    end = rows[-1]
    assert end["ledger"]["B"] == 0 and end["stops"]["B"] == end["targets"]["B"] == 0
    assert end["ledger_total"] == end["journal_implied"] == end["broker"] == first["ledger"]["A"]
    assert end["journal_allocations"] == 2 and not end["exposure_halt"] and not end["alerts"]
    assert "MANUAL INTERVENTIONS, never counted: 1" in count
    assert "completed round trips: 0 of 36" in count


def test_the_three_wrong_orders(tmp_path):
    out = R.wrong_orders(tmp_path)
    (a,) = out["sells before reducing"]
    assert a["excess"] == R.SOLD and a["exposure_halt"]
    assert {RP.HAND_ALERT, RP.SELLS_ALERT} <= set(a["alerts"])
    b0, b1, b2 = out["forgets the target"]
    assert b0["excess"] == R.SOLD and b0["paper_halt"] and not b0["alerts"]  # nothing is read
    assert b1["excess"] == R.SOLD and RP.SELLS_ALERT in b1["alerts"] and b1["exposure_halt"]
    assert b1["requests"] == ["PENDING"] and b1["ledger"]["B"] == b0["ledger"]["B"]  # it waits
    assert b2["excess"] == 0 and b2["requests"] == ["APPLIED"]
    assert b2["ledger_total"] == b2["journal_implied"] == b2["broker"]
    c0, c1 = out["reduces and sells with no HALT"]
    assert c0["stops"]["B"] == c0["ledger"]["B"]  # resized back by the core before the sale
    assert c1["excess"] == R.SOLD and {RP.HAND_ALERT, RP.SELLS_ALERT} <= set(c1["alerts"])
