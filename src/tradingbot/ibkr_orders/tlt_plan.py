"""The repeatable one-share TLT paper session: its FIXED probe menu, its limits and its plan
(SDK-free; the probes themselves are in ``tlt_session.py``). NOT authorized to run: the owner
merges, and approves each session (its date, its pinned commit, its probes in order).

A session's plan is its New York date and the probes it runs, in order, each at most once. It is
given on the command line when the session's journal is created (``scripts/ibkr_paper_init_
journal.py --session-date ... --probes ...``), sealed into the journal's header before anything
connects (``plan_header``), and every later command must name the same plan or is refused. The
menu cannot be extended at run time: a name that is not a key of ``PROBES`` is refused.
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from types import MappingProxyType
from zoneinfo import ZoneInfo

from tradingbot.ibkr_orders.caps import PAPER_TLT_SESSION, SESSION_DAY_ZONE

NEW_YORK = ZoneInfo(SESSION_DAY_ZONE)

# --- the session's limits (Part B2), code constants -------------------------------------------
SESSION_TYPE = PAPER_TLT_SESSION  # TLT, 1 share, 150 USD, LMT/STP, DAY, 12 submissions (caps.py)
LATEST_START_NEW_YORK = (15, 0)  # no probe STARTS at or after 15:00 New York
FLAT_BY_NEW_YORK = (15, 45)  # a probe starts only if its longest run ends by 15:45 New York
MAX_HOLD_SECONDS = 300  # a share is held at most 5 minutes (P7)
# P4's second read: at least this long after its first, on the same New York date
P4_SECOND_READ_AFTER_SECONDS = 3600
# the steps before the first probe (not probes; each repeatable until it passes)
SESSION_REFUSAL = "session-refusal"  # Read-Only API ON: order mode must refuse
SESSION_LOOKUPS = "session-lookups"  # reads: TLT 0, no working order of any client, a LIVE quote
SESSION_CHECKS = (SESSION_REFUSAL, SESSION_LOOKUPS)


@dataclass(frozen=True)
class Probe:
    name: str
    question: str
    worst_case: int  # submissions (PLACE_ORDER frames) at most, every way through it
    order_capable: bool  # it places an order itself
    owner_hands: bool  # the owner acts in TWS; the runner prints what and waits at the terminal
    longest_seconds: int  # bound of its run, for the 15:45 rule (generous)
    inside: str = ""  # runs inside that probe (its command), never by its own


PROBES = MappingProxyType({p.name: p for p in (
    Probe("P1", "What does TWS itself do to an attached stop when its parent is cancelled?",
          worst_case=2, order_capable=True, owner_hands=False, longest_seconds=120),
    Probe("P2", "Does the acknowledgement arrive with Bypass Order Precautions UNCHECKED?",
          worst_case=1, order_capable=True, owner_hands=True, longest_seconds=120),
    Probe("P3", "Does our cancel reach our own order by its reference after a reconnect?",
          worst_case=1, order_capable=True, owner_hands=False, longest_seconds=180),
    Probe("P4", "Do completed orders and executions show every row of the session, with "
                "references, for the whole day?",
          worst_case=0, order_capable=False, owner_hands=False, longest_seconds=120),
    Probe("P5", "How long after a submission does a requested open-orders read show the order?",
          worst_case=3, order_capable=True, owner_hands=False, longest_seconds=180),
    Probe("P6", "Does an order placed by hand in TWS (another client) appear to the bot: open "
                "orders, completed orders, executions? Can the bot cancel it?",
          worst_case=0, order_capable=False, owner_hands=True, longest_seconds=900),
    Probe("P7", "A stop that really fires: is the fill reported, the ledger reconciled, the "
                "account flat?",
          worst_case=5, order_capable=True, owner_hands=False, longest_seconds=600),
    Probe("P8", "Real-clock timing: position reads 5 s apart while a share is held with its "
                "stop", worst_case=0, order_capable=False, owner_hands=False,
          longest_seconds=0, inside="P7"),
    Probe("P9", "What does the broker answer to a cancel of an order that has already ended, "
                "and what do its reads show for such an order?",
          worst_case=1, order_capable=True, owner_hands=False, longest_seconds=240),
)})
# the step names a command may give: the two session checks, then the probes (P8 runs inside P7)
STEPS = (*SESSION_CHECKS, *PROBES)

_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class PlanRefused(ValueError):
    """The plan (or its date) is not one this session type can run. Nothing was created."""


def parse_session_date(text: str) -> date:
    """``YYYY-MM-DD`` (the New York date of the session)."""
    if not isinstance(text, str) or not _DATE.match(text):
        raise PlanRefused(f"the session date must be YYYY-MM-DD, not {text!r}")
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise PlanRefused(f"{text!r} is not a date") from None


def parse_probes(text: str) -> tuple[str, ...]:
    """``P1,P3,P5,P4``: the probes in order (validated by ``validate_plan``)."""
    if not isinstance(text, str) or not text.strip():
        raise PlanRefused("no probe named: a session runs at least one probe")
    return validate_plan(tuple(x.strip() for x in text.split(",")))


def validate_plan(probes: Sequence[str]) -> tuple[str, ...]:
    """The probes of one session, in order, each at most once, only from the fixed menu; P8 only
    immediately after P7 (it runs inside P7's hold); P4 (if named) LAST (it reads "at the end",
    and its second read comes an hour later); the worst case of the whole plan within the
    session's cap of 12 submissions. Returns the plan as a tuple, or raises ``PlanRefused``."""
    plan = tuple(probes)
    if not plan:
        raise PlanRefused("no probe named: a session runs at least one probe")
    unknown = [p for p in plan if p not in PROBES]
    if unknown:
        raise PlanRefused(f"not on the fixed menu {sorted(PROBES)}: {unknown}")
    twice = sorted({p for p in plan if plan.count(p) > 1})
    if twice:
        raise PlanRefused(f"named more than once: {twice} (each probe runs at most once)")
    for i, p in enumerate(plan):
        inside = PROBES[p].inside
        if inside and (i == 0 or plan[i - 1] != inside):
            raise PlanRefused(f"{p} runs inside {inside}: name it immediately after {inside}")
    if "P4" in plan and plan[-1] != "P4":
        raise PlanRefused("P4 reads 'at the end' (and again an hour later): name it last")
    worst = worst_case(plan)
    if worst > SESSION_TYPE.max_submissions:
        raise PlanRefused(f"the plan's worst case is {worst} submissions, more than the "
                          f"session's {SESSION_TYPE.max_submissions}")
    return plan


def worst_case(plan: Sequence[str]) -> int:
    return sum(PROBES[p].worst_case for p in plan)


def plan_header(day: date, probes: Sequence[str]) -> dict:
    """What the journal's header seals for one session (``counter.init_journal(plan=...)``)."""
    plan = validate_plan(probes)
    return {"session_type": SESSION_TYPE.name, "session_date": day.isoformat(),
            "probes": list(plan), "worst_case_submissions": worst_case(plan),
            "max_submissions": SESSION_TYPE.max_submissions}


def new_york_date(moment: datetime) -> date:
    return moment.astimezone(NEW_YORK).date()
