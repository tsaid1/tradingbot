"""paper-portfolio-1: the runbook of a sale by hand, its commands and words (DECIDED 94, PF3)."""
# One line only: tests/_decision_corpus.py reads every string literal of a test module as a post.
#
# The lead's item 7 (docs/RUNTIME.md, paper portfolio mode, "A sale by hand"). The listing the owner
# reads first (scripts/paper_portfolio_count.py --held: each idea held, what it holds, its orders'
# references); the path without the execution id under the HALT (the first cycle's alert gives the
# command naming each idea's orders; nothing is sent meanwhile); the runbook's commands as the CLI
# accepts them; no market name beside two numbers in the runbook. Tests' timings; invented data.
from __future__ import annotations

import contextlib
import io
import re
import runpy
import sys

import pytest

pytest.importorskip("ibapi")

import pf_hand as K
import pf_harness as H
from test_pf_manual_sale_halt import frames
from test_pf_manual_sale_journal import SOLD
from test_pf_refused_close import alerts, events, two_ideas

from tradingbot.runtime import portfolio as RP

RUNBOOK = H.REPO / "docs" / "RUNTIME.md"


def held_listing(run) -> str:
    script = H.REPO / "scripts" / "paper_portfolio_count.py"
    out, argv = io.StringIO(), sys.argv
    sys.argv = [str(script), "--state-dir", str(run.root / "state"), "--held"]
    try:
        with contextlib.redirect_stdout(out), pytest.raises(SystemExit) as end:
            runpy.run_path(str(script), run_name="__main__")
    finally:
        sys.argv = argv
    assert end.value.code == 0
    return out.getvalue()


def test_the_listing_names_each_idea_held_and_its_orders(tmp_path):
    with H.PortfolioRun(tmp_path / "run") as run:
        two_ideas(run)
        text = held_listing(run)
        for p in run.service.coordinator.store.positions():
            assert f"idea {p.idea_id}." in text
            assert f"holds {p.quantity}; its stop's reference ends with {p.stop_ref}" in text
        assert "TLT" not in text  # no market beside the numbers


def test_without_the_execution_id_the_first_cycle_gives_the_command_and_sends_nothing(tmp_path):
    with H.PortfolioRun(tmp_path / "run") as run:
        _, ref_b = two_ideas(run)
        idea_b = K.idea_id(run, ref_b)
        held_b = int(run.service.coordinator.store.position(idea_b).quantity)
        K.halt_on(run)
        run.cycles(1)
        b = K.orders_of(run, ref_b)
        K.amend_in_tws(run, b["STP"], held_b - SOLD)
        K.amend_in_tws(run, b["TGT"], held_b - SOLD)
        ex = K.by_hand(run, SOLD)
        sent = frames(run)
        K.halt_off_and_start(run)  # step 4 skipped
        run.cycles(1)
        assert frames(run) == sent  # nothing sent: the guard refuses while the positions differ
        text = alerts(run)[RP.HAND_ALERT]
        pos = run.service.coordinator.store.position(idea_b)
        assert f"for idea {idea_b} (its stop {pos.stop_ref}, its target {pos.target_ref})" in text
        command = RP.attribute_command(idea_b, {ex: SOLD})
        assert command in text
        K.queue_attribution(run, idea_b, {ex: SOLD}, note=RP.HAND_NOTE)  # what the command queues
        run.cycles(1)
        assert K.requests(run)[-1]["status"] == "APPLIED"
        assert events(run, RP.HAND_SETTLED) and RP.HAND_ALERT not in alerts(run)


def test_the_alert_s_command_is_one_the_cli_accepts(tmp_path):
    # The command's words, parsed as the CLI parses them (its config aside): the attribute action,
    # the idea, the executions, the note and the exact confirmation.
    import shlex
    cmd = RP.attribute_command("8303:a1", {"0000e1a2.00000009.01.01": SOLD})
    words = shlex.split(cmd.replace("<paper runtime config>", "CONFIG"))
    i = words.index("attribute")
    assert words[i + 1:i + 3] == ["8303:a1", f"0000e1a2.00000009.01.01={SOLD}"]
    assert words[words.index("--confirm") + 1] == f"ATTRIBUTE 8303:a1 0000e1a2.00000009.01.01={SOLD}"
    assert len(words[words.index("--note") + 1]) >= 8


def test_the_runbook_has_the_five_steps_and_no_market_beside_two_numbers():
    text = RUNBOOK.read_text(encoding="utf-8")
    section = text[text.index("### A sale by hand (runbook; DECIDED 94)"):]
    for step in ("*Set the HALT.*", "*Reduce that idea's stop AND its target in TWS*",
                 "*Sell the shares by hand in TWS*", "*Queue the attribution, the same day.*",
                 "*Remove the HALT.*", "**A full sale**", "**Three wrong orders",
                 "**Not covered.**", "**The same day.**"):
        assert step in section, step
    for sentence in re.split(r"(?<=[.;:])\s", section):
        if re.search(r"\bTLT\b|\bSPY\b|\bQQQ\b|\bES\b|\bGC\b|\bCL\b", sentence):
            assert len(re.findall(r"\d+(?:\.\d+)?", sentence)) < 2, sentence
