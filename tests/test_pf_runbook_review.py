"""paper-portfolio-1: the runbook's statements the independent review found false, corrected (B4)."""
# One line only: tests/_decision_corpus.py reads every string literal of a test module as a post.
#
# docs/RUNTIME.md, paper portfolio mode. Nothing in TWS settles the campaign journal; "after any
# manual action in TWS, stop the service" contradicted "do not stop the service while anything is
# held". In this build a sale by hand, a missed session's fill or a changed contract id ends trading
# in that contract for the campaign; the runbook says so and gives the order of the owner's steps
# by hand (the review's C9). The behaviour itself is proved elsewhere (POSITION_DISAGREEMENT:
# tests/test_pf_rules.py; the stop's cancel refused by its dry check: tests/test_pf_binding.py).
from __future__ import annotations

import re
from pathlib import Path

RUNTIME = Path(__file__).resolve().parents[1] / "docs" / "RUNTIME.md"


def _section() -> str:
    text = RUNTIME.read_text(encoding="utf-8")
    return text[text.index("## Paper portfolio mode"):]


def test_the_false_statements_are_gone():
    s = _section()
    assert "settles it in TWS" not in s
    assert "After any manual action in TWS, stop the service" not in s
    assert "Do not\nstop the service while anything is held or works" in s


def test_the_end_of_trading_in_a_contract_and_the_owner_s_order_of_steps():
    s = _section()
    part = s[s.index("**When trading in a contract has ended.**"):]
    part = " ".join(part[:part.index("**After the campaign.**")].split())  # lines unwrapped
    for words in ("A sale by hand not attributed the same day",
                  "or a fill in a session the service missed",
                  "A changed contract id", "start is refused (`ContractChanged`)",
                  "every placement and amendment in that contract is refused",
                  "nothing in TWS or in the product settles it",
                  "Of the cancels, only a stop's is judged",
                  "The stops already at the broker keep working",
                  "it LOCKS ITSELF OUT (`PORTFOLIO_CONTRACT_CHANGED`",
                  "Paper mode refuses `clear-lockout`",
                  "wait until TWS shows each of them Cancelled",
                  "Filled or partly filled instead, those shares are already sold",
                  "the bot's sells still working there for the other ideas",
                  "beside one of the bot's stops"):
        assert words in part, words
    steps = [part.index(f"({n})") for n in (1, 2, 3)]
    assert steps == sorted(steps)


def test_no_market_name_beside_two_numbers_in_the_corrected_text():
    s = _section()
    for sentence in re.split(r"(?<=[.;:])\s", s[s.index("**Liveness.**"):]):
        if re.search(r"\bTLT\b", sentence):
            assert len(re.findall(r"\d+(?:\.\d+)?", sentence)) < 2, sentence
