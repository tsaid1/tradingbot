"""The operator's vocabulary: which human action resolves each exception kind, and the typed
confirmation each action needs. Plain strings, no imports, so the dashboard and the CLI can use it
without touching the execution core.

Every exception kind the execution core opens falls in exactly one class (a test keeps this list
complete):

* SETTLE: the outcome of an intent is unknown and only the operator, having checked the broker,
  can declare it (``execution.settlement.settle_intent``).
* CLEAR: an operator may close it, but only when a full broker sync and reconciliation made at
  that moment show the contract clean (the human fixes the account at the broker first).
* ACKNOWLEDGE: a record that needs a human to read it; it blocks no exposure, so acknowledging
  it changes nothing at the broker or in the ledger.
* EVIDENCE: never operator-clearable. Only broker evidence resolves it (a confirmed stop, a
  confirmed cancel, a successful sync, a clean reconciliation). Letting a human declare protection
  or broker state would let a typed word create unprotected exposure.

Two operator releases (the owner's decision 61, point 3; default exit mode only) are actions on an
exit or an idea, not classes of a record; the records they end name them by their phrase:

* RELEASE (``execution.settlement.release_exit_absent``): the owner attests that an exit of
  unknown outcome, or one settled NOT_AT_BROKER or CANCELLED and not proven ended, is absent at
  the broker for every client. It stands in for the broker's terminal records only.
* ATTRIBUTE (``execution.settlement.attribute_executions``): after a manual exit, the owner
  attributes the broker's own execution ids to one idea; each fill is applied once.
"""

from __future__ import annotations

SETTLE = "SETTLE"
CLEAR = "CLEAR"
ACKNOWLEDGE = "ACKNOWLEDGE"
EVIDENCE = "EVIDENCE"
RELEASE = "RELEASE"
ATTRIBUTE = "ATTRIBUTE"
# The one outcome a release declares (its phrase spells it).
RELEASE_OUTCOME = "ABSENT_AT_BROKER_ALL_CLIENTS"

SETTLEMENT_OUTCOMES = ("NOT_AT_BROKER", "FILLED", "CANCELLED")
# The two releases' phrases as the instructions below name them, with their placeholders; built
# from the same words as ``release_phrase`` and ``attribute_hint`` (a test keeps them equal).
RELEASE_REF = f"{RELEASE} <ref> {RELEASE_OUTCOME}"
ATTRIBUTE_IDEA = f"{ATTRIBUTE} <idea> <exec_id>=<quantity>,..."

EXCEPTION_ACTIONS: dict[str, tuple[str, str]] = {
    # kind: (class, what the operator does)
    "UNKNOWN_OUTCOME_ENTRY_NOT_RESENT": (
        SETTLE, "check the order at the broker, then settle its intent"),
    "UNKNOWN_OUTCOME_BEYOND_LOOKUP_HORIZON": (
        SETTLE, "check the order at the broker, then settle its intent"),
    "ENTRY_STATE_UNKNOWN": (SETTLE, "check the entry's fills at the broker, then settle its intent"),
    # Default exit mode, review S2: an exit of unknown outcome held back from a resend (its
    # cancel not confirmed, it had been seen working after its end, or it was already sent the
    # most times an exit is sent).
    "UNKNOWN_OUTCOME_EXIT_NOT_RESENT": (
        SETTLE, ("check the exit order at the broker for every client and cancel it if it works; "
                 "the shares it may still sell are not safe to sell by hand (a hand sale can be "
                 "sold a second time by it: short by up to its unfilled quantity); settle its "
                 "intent from what the broker shows, or, once you have checked it is absent for "
                 f"every client, release it: {RELEASE_REF} (not for an exit whose executions the "
                 "broker shows: its own row resolves it); if you already sold by hand, first "
                 f"attribute your executions: {ATTRIBUTE_IDEA}")),
    "LEDGER_REVERSAL": (
        CLEAR, "flatten the excess at the broker by hand, then clear (verified by reconciliation)"),
    "EXIT_NOT_NETTED": (ACKNOWLEDGE, "review the position and its stop; acknowledge"),
    "EXIT_WITHOUT_QUOTE": (ACKNOWLEDGE, "review the position and its stop; acknowledge"),
    "STALE_AFTER_UNKNOWN_OUTCOME": (ACKNOWLEDGE, "nothing was sent; acknowledge"),
    "MODIFY_NOT_CONFIRMED": (ACKNOWLEDGE, "compare the working stop with the ledger; acknowledge"),
    "PROTECTIVE_LEVEL_NOT_LOOSENED": (ACKNOWLEDGE, "review the kept level; acknowledge"),
    # The stop was placed again after an exit ended unfilled; the target was not (default mode).
    "PROTECTIVE_TARGET_NOT_REPLACED": (
        ACKNOWLEDGE, ("the stop alone protects the position; the target is not worked. Review; "
                      "acknowledge")),
    # Closes on its own once the entry's outcome is known and the idea is flat.
    "EXIT_WHILE_ENTRY_UNKNOWN": (
        ACKNOWLEDGE, ("the publisher exited while the entry's outcome was unknown: check the "
                      "position at the broker, exit by hand if one is held; acknowledge")),
    # An open PARTIAL_GROUP keeps reconciliation unclean (a safety discrepancy), so closing it can
    # lift blocks that wait on a clean reconciliation: it needs the evidence of a clear (note b).
    "PARTIAL_GROUP": (
        CLEAR, ("fix the half-executed group at the broker by hand if needed, then clear "
                "(verified by reconciliation)")),
    "UNPROTECTED_POSITION": (
        EVIDENCE, ("restore the stop or exit the position; before you sell by hand (default exit "
                   "mode), read the idea's HELD_WITHOUT_WORKING_STOP if it is open: an exit it "
                   "names may still sell those shares, so they are not safe to sell by hand: "
                   "cancel that exit at the broker first (a hand sale beside it can leave the "
                   f"account short), or, where it names it, release it: {RELEASE_REF}; after a "
                   f"hand exit (default exit mode): {ATTRIBUTE_IDEA}; clears when the stop is "
                   "confirmed")),
    "PROTECTION_UNVERIFIED": (EVIDENCE, "clears on the next successful broker check"),
    # An exit that had ended (its stop placed again) is seen working at the broker (default mode).
    "EXIT_SEEN_AFTER_ITS_END": (
        EVIDENCE, ("check the exit order at the broker; while it is shown working the bot "
                   "counts it as working and sizes the stop beside it; clears when its end is "
                   "confirmed (its fill, or a cancel the bot confirmed) or the idea is flat "
                   "(after repeated flips: only when the idea is flat)")),
    # An exit's cancel was not confirmed: the bounded mode's expiry cancel, or the default mode's
    # cancel of a revived exit shown ended. In the default mode a later exit of the idea that
    # could exceed the position with it is refused meanwhile (the owner's decision on c20a).
    "EXIT_CANCEL_UNCONFIRMED": (
        EVIDENCE, ("check the exit order at the broker: it may still work or may have filled; "
                   "nothing is placed for the idea meanwhile (in the default mode its unfilled "
                   "quantity counts as working: no stop is sized up beside it, and a later "
                   "close that could exceed the position with it is refused); clears on broker "
                   "evidence (a confirmed cancel, the order's end or its applied fill; in the "
                   "default mode also when the idea is flat and the order is not listed "
                   "working)")),
    # The bot cancelled a revived exit shown ended, to make sure it has ended (default mode).
    "EXIT_CANCELLED_TO_CONFIRM_END": (
        ACKNOWLEDGE, ("the bot cancelled the exit to make sure it had ended; the record says "
                      "whether it executed; acknowledge (clears on its own when the idea is "
                      "flat)")),
    # Default exit mode, rule R: an exit of unknown outcome held back (never sent again under its
    # ref) has ended unfilled or part filled; its one replacement waits for the rest of the
    # broker's proof (open only while it waits; the record says what is missing).
    "EXIT_FOUND_BEFORE_RESEND": (
        ACKNOWLEDGE, ("the held-back exit has ended and is never sent again under its ref; its "
                      "one replacement under a new ref waits for the rest of the broker's proof "
                      "(the record says what is missing), the stop working for what is held "
                      "meanwhile; if you exit by hand instead, attribute your executions: "
                      f"{ATTRIBUTE_IDEA} (the bot then sends nothing); acknowledge (clears on its "
                      "own when the replacement is sent or decided against, or when the idea is "
                      "flat)")),
    # Default exit mode, review S2 / D1: an order under an exit's ref listed working beside a flat
    # idea, after the exit filled, beside a second order under that ref, or (a resent exit) beyond
    # what the broker holds; the bot cancels it.
    "SURPLUS_EXIT_ORDER": (
        ACKNOWLEDGE, ("the bot cancels such an order and confirms the cancel; while "
                      "SURPLUS_EXIT_CANCEL_UNCONFIRMED is open for the same ref, cancel it by "
                      "hand; acknowledge")),
    # Default exit mode, review S2 round 2 (S1): the surplus order's cancel is not confirmed; it
    # may still work beside a flat contract, so new exposure in the instrument is blocked.
    "SURPLUS_EXIT_CANCEL_UNCONFIRMED": (
        EVIDENCE, ("cancel the order by hand at the broker; meanwhile its remaining quantity "
                   "counts as working (no stop beside it; a later close that could exceed the "
                   "position with it is refused); clears only on a confirmed cancel or once the "
                   "broker no longer lists it and shows it in its completed orders (never on its "
                   "absence from the open orders alone, nor on the idea being flat); if that "
                   "completed row is past the completed orders the bot reads, nothing clears it "
                   "and the instrument stays blocked")),
    # Default exit mode, the owner's decision on c20a: a later exit was refused beside an exit
    # whose cancel is unconfirmed, and shares are held without a working stop.
    "EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT": (
        EVIDENCE, ("check the unresolved order at the broker now (every client) and cancel it by "
                   "hand if it works; the shares without a stop are not safe to sell by hand "
                   "while it may be live (short by up to its unfilled quantity); once it is "
                   f"absent for every client, release it: {RELEASE_REF} (ref: the unresolved "
                   f"order, where the record names it); after a hand sale, {ATTRIBUTE_IDEA}; "
                   "clears when no such order is "
                   "counted any more and the bot's stop covers every share, or when the idea is "
                   "flat; a stop you place by hand does not clear it")),
    # Default exit mode, the owner's decision on the stop after a manual settlement: the bot's
    # stop is withheld until the broker's records prove the settled exit ended.
    "STOP_WITHHELD_AFTER_SETTLEMENT": (
        EVIDENCE, ("protection of the shares the settled exit may still sell is left to you, but "
                   "they are not safe to sell by hand while that exit may be live (short by up "
                   "to its unfilled quantity): check it at the broker for every client and "
                   "cancel it if found; once it is absent for every client, release it: "
                   f"{RELEASE_REF} (the bot then places only its own stop, after the position "
                   f"is confirmed); after a hand sale, {ATTRIBUTE_IDEA}; how many shares have "
                   "no working stop is the idea's own alert's to say "
                   "(HELD_WITHOUT_WORKING_STOP); without a release the bot counts that exit as "
                   "working until the broker shows a terminal record of each order sent under "
                   "its ref (none listed working), the position is confirmed and every working "
                   "order on the exit side is the bot's; it clears then, or when the idea is "
                   "flat; while a stop or order of yours works on the exit side it stays open "
                   "until the idea is flat")),
    # Rule R (DECIDED 61 and 62, default exit mode): an exit held back after a lost
    # acknowledgement has ended (or was taken over), and no replacement is sent; the record says
    # why (superseded, flat, taken over or completed by the operator, already replaced, or the
    # check that refused it).
    "EXIT_REPLACEMENT_NOT_SENT": (
        ACKNOWLEDGE, ("no replacement is sent for the exit (the record says why); if the "
                      "publisher's exit should still be carried out for what is held, exit by "
                      f"hand and attribute your executions: {ATTRIBUTE_IDEA}; acknowledge")),
    # DECIDED 62, point 3 (default exit mode): shares held without the bot's working stop (a
    # resting or unresolved exit commits shares but protects none); the whole without-a-stop
    # class, one record per idea and stretch without a stop. UNPROTECTED_POSITION (the protection
    # check's own record, blocking) may be open beside it and states no such count.
    "HELD_WITHOUT_WORKING_STOP": (
        EVIDENCE, ("the record names what is held, what has no working stop and what the "
                   "resting or unresolved exits may still sell (the idea's own, and in a "
                   "contract ideas share the other ideas'); those shares are not safe to "
                   "sell by hand while such an exit may work (a hand sale beside it can leave the "
                   "account short): cancel those exits at the broker first, or, for an exit the "
                   f"record names as releasable, release it: {RELEASE_REF}; in a contract ideas "
                   "share (or when the broker holds less than the ledger) it also says how many "
                   "could be sold by hand without an order of the bot's (every idea's stops, "
                   "targets and exits) selling them too: sell no more; protect by hand "
                   f"meanwhile; after a hand sale, {ATTRIBUTE_IDEA} (if you already sold by hand, "
                   "attribute it rather than sell again); clears when the bot's stop covers every "
                   "share held or the idea is flat")),
    "ENTRY_REMAINDER_NOT_CANCELLED": (
        EVIDENCE, "cancel the remainder at the broker; clears when the cancel is seen"),
    "BROKER_STATE_UNKNOWN": (EVIDENCE, "restore the broker connection; clears on a full sync"),
    "BROKER_RECONNECT_PENDING": (
        EVIDENCE, "restore the session; clears after a full sync and reconciliation"),
    "OPERATOR_SETTLEMENT_UNVERIFIED": (
        EVIDENCE, ("clears after the settle period, repeated no-trace lookups and a clean "
                   "reconciliation of the contract; for an exit you settled NOT_AT_BROKER or "
                   "CANCELLED (default mode) also only once the broker shows it ended or your "
                   "release takes effect, even when the idea is flat (a fill of it would open "
                   "the other side): check it at the broker for every client, cancel it if "
                   f"found, then {RELEASE_REF}")),
    "SETTLEMENT_DIFFERS_FROM_BROKER": (
        CLEAR, ("the broker's executions differ from your FILLED declaration: check the position "
                "at the broker, then clear (verified by reconciliation)")),
    # Correction 1 of the counted-once fix: an order row whose filled quantity differs from the sum
    # of the store's fills for it (checked at each start).
    "ORDER_FILLS_DISAGREE": (
        CLEAR, ("the store was changed outside the bot or damaged: compare the idea's ledger with "
                "the broker's executions of the order and its position, fix the account at the "
                "broker if needed, then clear (verified by reconciliation; it opens again at the "
                "next start while the two differ)")),
    # Correction 1 of the counted-once fix: a FILLED declaration an earlier version recorded and
    # did not finish; its quantities and its order's executions wait until you deal with it.
    "DECLARED_FILL_FROM_EARLIER_VERSION": (
        CLEAR, ("compare the idea's ledger with the broker's position and every execution of the "
                "order at the broker (all clients); then either settle the order's total "
                "(SETTLE <ref> FILLED <total> @ <price>, executions reported before your "
                "declaration included: accepted only if the ledger then agrees with the broker), "
                "or, once the contract reconciles clean as it stands (the executions held for the "
                "row aside; trade any difference at the broker by hand first), clear it: the "
                "ledger is kept and the held executions replace the declaration")),
    "SETTLED_INTENT_CONTRADICTED": (
        CLEAR, ("the broker shows the settled order after all: review the extra position at "
                "the broker, then clear (verified by reconciliation)")),
}
UNRESOLVED_INTENT_ACTION = (SETTLE, "check the order at the broker, then settle the intent")
SIGNAL_ACTION = (ACKNOWLEDGE, "review the held signal; acknowledge")


def action_for(kind: str) -> tuple[str, str]:
    """The operator action class and instruction for an exception kind (unknown kinds: EVIDENCE,
    never operator-clearable, which fails closed)."""
    if kind.startswith("SIGNAL_"):
        return SIGNAL_ACTION
    return EXCEPTION_ACTIONS.get(kind, (EVIDENCE, "no operator action; investigate"))


def settle_phrase(order_ref: str, outcome: str, quantity: int | None = None,
                  price: str | None = None) -> str:
    """``SETTLE <ref> <outcome>``; for FILLED also what is declared: ``... FILLED <qty> @ <price>``
    (review F5), with the price exactly as the operator enters it."""
    if outcome == "FILLED":
        qty = quantity if quantity is not None else "<quantity>"
        px = str(price).strip() if price is not None else "<price>"
        return f"SETTLE {order_ref} FILLED {qty} @ {px}"
    return f"SETTLE {order_ref} {outcome}"


def clear_phrase(exc_id: int, kind: str) -> str:
    return f"CLEAR {exc_id} {kind}"


def acknowledge_phrase(exc_id: int, kind: str) -> str:
    return f"ACKNOWLEDGE {exc_id} {kind}"


def acknowledge_signal_phrase(exc_id: int, kind: str) -> str:
    return f"ACKNOWLEDGE SIGNAL {exc_id} {kind}"


def lockout_phrase(account: str) -> str:
    return f"CLEAR LOCKOUT {account}"


def release_phrase(order_ref: str) -> str:
    """``RELEASE <ref> ABSENT_AT_BROKER_ALL_CLIENTS``: the owner checked every client at the broker
    and the order under ``order_ref`` is absent. The one source of this phrase: every record text
    that names the release builds it here."""
    return f"{RELEASE} {order_ref} {RELEASE_OUTCOME}"


def attribute_phrase(idea_id: str, executions: dict[str, int]) -> str:
    """``ATTRIBUTE <idea> <exec>=<qty>,...``: exec ids sorted; each quantity is what is attributed
    to THIS idea (one execution may be split between ideas that share a contract)."""
    return f"{ATTRIBUTE} {idea_id} " + executions_text(executions)


def attribute_hint(idea_id: str) -> str:
    """The attribution's phrase for ``idea_id`` as a record names it, the executions still to be
    filled in (``ATTRIBUTE <idea> <exec_id>=<quantity>,...``). The one source of that hint."""
    return f"{ATTRIBUTE} {idea_id} <exec_id>=<quantity>,..."


def executions_text(executions: dict[str, int]) -> str:
    """The canonical ``<exec>=<qty>,...`` of an attribution (exec ids sorted), as in its phrase."""
    return ",".join(f"{e}={q}" for e, q in sorted(executions.items()))


def execution_id_problem(exec_id: str) -> str | None:
    """Why ``exec_id`` cannot name a broker execution in a phrase (None when it can): empty,
    padded, or holding a space, a comma or an equals sign (the phrase's own separators)."""
    if not exec_id or exec_id != exec_id.strip():
        return "an execution id is empty or padded"
    if any(ch.isspace() or ch in ",=" for ch in exec_id):
        return f"execution id {exec_id!r} holds a space, a comma or an equals sign"
    return None


def parse_executions(text: str) -> dict[str, int]:
    """``<exec>=<qty>,...`` -> {exec: qty}. Raises ValueError on anything else, on a quantity
    that is not a positive whole number, and on the same execution id named twice."""
    out: dict[str, int] = {}
    if not text or not text.strip():
        raise ValueError("name at least one execution as <exec_id>=<quantity>")
    for part in text.strip().split(","):
        exec_id, sep, qty = part.partition("=")
        if not sep:
            raise ValueError(f"{part!r} is not <exec_id>=<quantity>")
        problem = execution_id_problem(exec_id)
        if problem:
            raise ValueError(problem)
        if not qty.isdigit() or int(qty) <= 0:
            raise ValueError(f"the quantity for {exec_id} must be a positive whole number")
        if exec_id in out:
            raise ValueError(f"execution {exec_id} is named twice in one request")
        out[exec_id] = int(qty)
    return out
