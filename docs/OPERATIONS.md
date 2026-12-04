# Operations runbook (mock mode)

Three processes: the **service** (`scripts/run_service.py`), the **watchdog**
(`scripts/tb_watchdog.py`, every 60 s) and the **dashboard** (`streamlit run dashboard/app.py`, pages
*Execution* and *Exceptions*). All read one runtime TOML (`TRADINGBOT_RUNTIME_CONFIG`, default
`~/.config/tradingbot/runtime.toml`). Only the simulated broker exists; no operator action below
sends an order.

## Start and stop

* Once, before the first start: `PYTHONPATH=src python scripts/tb_operator.py --config <toml> init`
  creates the operator queue (`<state_dir>/operator.sqlite3`). Nothing else creates it: the
  service, the CLI and the dashboard only open an existing queue. Without it the service runs, but
  operator actions are disabled and `OPERATOR_QUEUE_UNAVAILABLE` stays open.
* By hand: `PYTHONPATH=src python scripts/run_service.py --config <toml>`; Ctrl-C stops it cleanly.
* Under launchd: copy `ops/launchd/com.example.tradingbot.{service,watchdog}.plist.template` to
  `~/Library/LaunchAgents/` without `.template`, replace every `__PLACEHOLDER__` with an absolute
  path (keep the state and log directories outside cloud storage), then
  `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.tradingbot.service.plist`
  (same for the watchdog). Stop: `launchctl bootout gui/$(id -u)/com.example.tradingbot.service`.
  The service restarts only after a non-zero exit. Logs: `~/Library/Logs/tradingbot/*.log`,
  rotated at 5 MB, 5 kept.
* A second service on the same state directory refuses to start (exit 2): the store is locked.

## Before the first run on an existing journal (declared fills)

This version counts a `FILLED` declaration and the broker's later report of it as one fill, and
marks every declared row it writes. A declaration an earlier version recorded was counted by the
earlier rule: the declared part, not the order's total, with the broker's executions added on top.
There is no return to an earlier version once this version has recorded a declaration: an earlier
version ignores the mark and the `KEPT` state, so it would read those rows with its own rule (it
would count a late execution on top of a kept declaration). Before the first run on a journal an
earlier version wrote:

1. Stop the service, and make sure no `tb_operator.py apply` runs: the store must not change while
   you look.
2. List the declared rows, read only: `sqlite3 -readonly <state_dir>/execution.sqlite3 "SELECT
   exec_id, order_ref, idea_id, role, quantity, declared_quantity, declared_state FROM exec_fills
   WHERE declared_quantity IS NOT NULL ORDER BY rowid;"`. `quantity` is what still counts,
   `declared_quantity` what was declared (an earlier version stored only the part declared after
   the executions the broker had already reported). Also list the orders whose fills disagree with
   their order row, the check this version makes at every start (`ORDER_FILLS_DISAGREE`, blocking):
   `sqlite3 -readonly <state_dir>/execution.sqlite3 "SELECT o.order_ref, o.idea_id,
   o.filled_quantity, COALESCE(SUM(f.quantity),0) FROM exec_orders o LEFT JOIN exec_fills f ON
   f.order_ref=o.order_ref GROUP BY o.order_ref HAVING o.filled_quantity !=
   COALESCE(SUM(f.quantity),0);"`. It should list nothing; an order it lists blocks its contract
   from the first start, and again at every start while the two differ.
3. For each row, compare in its contract: the ledger of every idea there (`SELECT idea_id,
   quantity, status FROM exec_positions`), the order's executions already in the ledger (`SELECT
   exec_id, quantity FROM exec_fills WHERE order_ref='<ref>' AND declared_quantity IS NULL`), the
   broker's position, and every execution of the order at the broker, for every client.
4. `REPLACED` rows are finished and never touched again. If the ledger of such an exit's idea is
   below the broker's position, the earlier version counted that fill twice: reconciliation shows
   the difference (not clean), but no record blocks the contract for it, and no command raises a
   ledger. The only remedy is a trade at the broker: sell (for a short idea, buy back) the shares
   the ledger lost until the account matches the ledger the earlier version left. Those are real
   shares, and no stop of the bot's covers them. Decide that before the first run.
5. `DECLARED` and `PARTIAL` rows are what to settle by hand before the first run. From the first
   sync each is named by `DECLARED_FILL_FROM_EARLIER_VERSION` (alerts, below), left as it is,
   its order's executions wait and its contract is blocked. Deal with each record the same
   trading day: the waiting executions are read from the broker's execution list, which keeps
   them only for its execution window (at IBKR, the day); after it the record counts none
   waiting, your total is no longer checked against them, and they never reach the store's
   fills. Work out the order's total from the broker's
   executions (all clients; executions reported before your declaration included). If the ledger,
   with that total and every execution of the order, would not equal the broker's position (an
   exit row already `PARTIAL` usually means the earlier version moved the rest the wrong way),
   trade the difference at the broker by hand first (where the ledger is below the broker, that
   means selling real shares no stop of the bot's covers). Then queue `settle <ref> FILLED --quantity
   <total> --price <avg>` and apply it while the service is still stopped (`tb_operator.py apply`):
   it is accepted only if the ledger then agrees with the broker. Or start the service and CLEAR
   the record once reconciliation is clean as it stands (the waiting executions aside).
6. Start the service. On *Exceptions*, no `DECLARED_FILL_FROM_EARLIER_VERSION` is open (or each
   open one is one you are working on) and reconciliation is clean.

## Halt and clear

* Engage: the dashboard button, or `touch <paths.halt_file>`. While it exists, nothing that adds
  exposure is sent or amended, working entries are cancelled, stops still follow the position, and
  publisher exits are refused (`HALTED_ACTION_REFUSED`; the broker stop stays the protection).
* Clear: type `RESUME` on either page, or `rm <paths.halt_file>`. The service resumes next cycle.
* The service engages the halt itself on an identity lockout. Clear the lockout first, then the halt.

## Alerts and what to do

Each alert notifies once when it opens, again every `[notify] realert_seconds` (default 1 h) while
it stays open, and closes when its cause is gone. Channels: the notifications log, the alerts file
(`<state_dir>/alerts.jsonl`, shown on *Exceptions*) and, optionally, macOS. An alert counts as
notified only once a durable channel (the log or the alerts file) has accepted it; if none did, it
stays open and un-notified and is sent again on the next cycle, so a failed channel never loses
an alert.

| Alert | Meaning | Action |
|---|---|---|
| `ENTRY_UNKNOWN_OUTCOME` | An entry or add was sent and its outcome is unknown. It is never resent, and its contract is blocked. | Look the order up at the broker. If it does not appear on its own, settle it (below). |
| `EXIT_WHILE_ENTRY_UNKNOWN` | A publisher exit (close or reduce) arrived while the acknowledgement of an entry or add of that idea was unknown. Nothing is sent, cancelled or resent for it, so if the entry filled the idea may still hold a protected position after the publisher left. It blocks nothing. | Check the position at the broker and exit by hand if one is held. The alert closes on its own once the entry's outcome is known and the idea is flat (a settlement counts), or when you acknowledge it. |
| `UNPROTECTED_POSITION` | No working stop is confirmed for the position, or the check failed. Its text is the protection check's: what the ledger holds, what the working stop covers, and why it is not confirmed (a price or backstop mismatch, the broker's position). It is not the default exit mode's alert for shares without a working stop: that is `HELD_WITHOUT_WORKING_STOP` alone, which may be open beside it (and this record may be open alone, when the bot's stop covers every share held but, for example, the broker's position differs); it states no count of shares without a stop. With `BROKER_POSITION_DIFFERS` in the detail, the broker holds a different quantity than the ledger: the stop and target are never sized above what the broker holds, and are reduced below the ledger only on corroborated evidence (an exit fill visible in executions made after the idea's last fill or settlement and not used before, or the lower position read consistently over the settle period), never on one read; the contract is blocked. After an exit that ended without flattening the idea (rejected, the rest cancelled, refused or halted), the stop its netting cancelled is placed again once, for what is still held (journal `PROTECTIVE_STOP_REPLACE_SUBMIT`, a new order `<entry>.STP<n>`); this alert then means that placement did not reach the broker (rejected, `PROTECTIVE_STOP_REPLACE_ACK_LOST`, `PROTECTIVE_STOP_REPLACE_FAILED`) or was not made (`PROTECTIVE_STOP_NOT_REPLACED` names why: a reference-series stop or a backstop is never placed again by the bot, and neither is a stop after an exit with a submission of unknown outcome that only no-trace lookups resolved, because that exit may still work or have filled at the broker). It is never placed a second time for the same end: only when that exit was later shown working again, and its end was then confirmed by a cancel the bot asked and confirmed, does the stop come back once more, at most twice (see `EXIT_SEEN_AFTER_ITS_END`). A position left without a stop by a build before this change is not healed by it. | Check the stop at the broker. If the broker holds less than a settlement declared, correct it with `settle <ref> FILLED` naming the true total; if it holds more, deal with the excess by hand. After a failed placement: the publisher's next close still works and flattens the idea, or exit by hand at the broker. After "unknown outcome that only no-trace lookups resolved": look up the exit order under its ref at the broker (open, filled or cancelled); if it works or filled, the position will be or is flat; if it is gone and the position is held, exit it. `settle` cannot help here: the exit has ended by then, so a settlement of it is refused (`INTENT_NOT_UNRESOLVED`), and a stop you place by hand is not the bot's order, so the alert stays open beside it (it protects the shares, but the bot does not know it). The position therefore stays unprotected in the bot's view until the idea is flat in its ledger, which only the bot's own orders do (the publisher's next close). An exit you make by hand at the broker removes the risk, but its fill is not the idea's and the ledger does not move until you attribute it (`attribute`, below, default mode). The alert clears only on evidence: a confirmed stop or a flat position. |
| `BROKER_FAILURE` | The broker is unreadable, or its state is not yet verified. New exposure is blocked. | Check TWS or the gateway. The service retries on its own. |
| `BROKER_RECONNECTED` | The session is back. The alert lists the fills and order ends adopted while it was down. | Read the list. If the resync waits on a discrepancy, resolve that first. |
| `BROKER_IDENTITY_MISMATCH` | The session came back under another account, or its identity check failed. The service stops touching the broker and engages the halt. | Connect the expected account, clear the lockout, then clear the halt. |
| `RECONCILIATION_DISCREPANCY`, `STUCK_INTENT` | The ledger and the broker disagree, or an intent has stayed unresolved. | Compare the two pages with the broker. |
| `LEDGER_REVERSAL` | An exit filled more than the position: the account went through flat. | Flatten the excess at the broker by hand, then CLEAR it. |
| `EXIT_REFUSED`, `HALTED_ACTION_REFUSED` | A publisher exit or amendment was not executed. In a delivery session (paper mode on the collector's delivery file), one of a family the ledger holds when it is classified is titled "HELD FAMILY: exit or amendment of <family> (you hold <contract>) not executed", fixed from then on; where the session cannot place it (no journal row for its action or one naming no asset (a close that names none), a family the mapping does not carry, a family it carries while a held share's mapping terms are missing or cannot be read or while an opening or add the bot sent may still fill or has filled without its share in the ledger yet, or no family placed while its asset contains one of the mapping's names for a family it carries, such as SPX or SPY for the one-share experiment), the refusal keeps the common title and is re-sent. | Check the position and its stop; exit by hand if needed, then acknowledge. In paper mode: exit or protect in TWS if needed; the alert cannot be acknowledged (no operator tool runs there), it stays open and is re-sent; any manual action ends the session (docs/RUNTIME.md). |
| `EXIT_REFUSED_NOT_HELD` | A delivery session only: an exit or amendment of a family the mapping carries that the ledger did not hold when it was classified (no opening of the bot's working then), or of an asset the mapping ties to no family it carries, was not executed; a share of that family opened afterwards does not make it loud again. Told once, never re-sent; its exception stays in the journal and on the Execution page. | While a share is held, or when one is opened just after it, read it: it may be a close of the held share written under a name the mapping does not carry, or taking another asset from an earlier clause of its post (docs/RUNTIME.md); if so, act as for `EXIT_REFUSED`. Otherwise nothing for the share. |
| `EXECUTION_EXCEPTION` with `PROTECTIVE_TARGET_NOT_REPLACED` | An exit ended without flattening the idea; only the stop is sent again, not the target that was cancelled for the exit: placed apart from the stop, outside their one-cancels-other bracket, the two could sell more than is held. If `UNPROTECTED_POSITION` is also open, the stop is not working either. The target level is not worked; a later target change, or a change of stop and target together, fails as a whole (`MODIFY_NOT_CONFIRMED`). It blocks nothing. | Review the position: the bot exits it on the publisher's next close or at the stop, not at the target. Acknowledge, or let it close on its own when the idea is flat. |
| `EXECUTION_EXCEPTION` with `EXIT_SEEN_AFTER_ITS_END` | An exit that had ended (so its stop was placed again) was then shown working at the broker under its own ref. While it is shown working the bot counts it as working and sizes the stop beside it (cancelled when everything held is committed). No stop is placed again for it on the broker's word alone: once the broker has shown it ended on 3 reads over 10 s (the defaults `exit_no_trace_lookups` and `settle_seconds`), the bot cancels that exit and confirms the cancel; only then is the record resolved (journal `EXIT_ENDED_AGAIN`) and the stop placed again for what is held. Meanwhile `UNPROTECTED_POSITION` is open. A failed read does not restart that count; a restart of the service does, so restarts before every counted read keep the stop away (you then see both alerts staying open: protect or exit by hand). This is followed at most twice per exit. At the third confirmed end the record opens once more saying the broker has shown it working and ended again 3 times and that its stop is not placed again any more; then `UNPROTECTED_POSITION` stays open too, and the bot no longer journals the order's flips. | Check the order at the broker. A single revival needs nothing from you: the bot confirms the end itself. After the bound: find out at the broker whether the exit order is still alive; if it is gone and the position is held, protect or exit it by hand (the bot does not place the stop again). The record clears on its own when the exit's end is confirmed (below the bound) or when the idea is flat; it cannot be cleared by hand. |
| `EXECUTION_EXCEPTION` with `EXIT_CANCELLED_TO_CONFIRM_END` | Default mode. The bot cancelled an exit that had been seen working after its end and was then shown ended, to make sure it had ended, and the broker confirmed it no longer works. The record says whether it executed ("it did not execute", or "it executed 1 of 2 before the cancel, and no more"); an exit that filled gets only a journal row. The idea's stop may then be placed again for what is held. It is raised only while the idea still holds a position and the exit did not fill. | Nothing is required; read it and acknowledge it. The publisher's next close or stop change goes through the normal path. It also clears on its own when the idea is flat. |
| `EXECUTION_EXCEPTION` with `EXIT_CANCEL_UNCONFIRMED` (default mode) | That cancel was not confirmed: the request was refused or not acknowledged, the order was still listed, or the broker could not be read. The exit may still be working or may have filled. Nothing is placed for the idea while it is open: its unfilled quantity counts as working, so no stop is placed or sized up beside it. The bot asks again after the broker has again shown the exit ended on 3 reads over 10 s, at most 3 times in all. | Check the exit order at the broker. If it is still working, cancel it there or let it work; if it is gone and the position is held, protect or exit by hand. It clears when a later cancel is confirmed, when the order's own fill is applied, or when the idea is flat and the order is not listed working; after the third attempt it stays open until one of those. While it is open a later publisher close of the idea that together with that exit could exceed the position is refused (`EXECUTION_EXCEPTION` with `EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT` below). |
| `EXECUTION_EXCEPTION` with `UNKNOWN_OUTCOME_EXIT_NOT_RESENT` (default mode) | An exit was sent, its acknowledgement was lost, and the broker shows no trace of it. Rule R: it is NEVER sent again under its ref ("not found", elapsed time and an unchanged position prove nothing; a broker can hide a live order and deny it). The bot asks the broker to cancel it, at most 3 times (each after a new run of lookups; a restart included), so that a hidden live order becomes a visible ended one; whatever the answer, nothing is sent. It counts as working for its unfilled quantity: no stop of the bot's works for what it may still sell, and a later publisher exit that with it could exceed what is held is refused. The text leads with what it may still sell of what is held, what a hand sale beside it risks, the action and the release by its phrase, and follows the order's state; the count of shares without a working stop is in the idea's `HELD_WITHOUT_WORKING_STOP`. New exposure in the contract is blocked. When the idea is flat while the order may still execute, the record stays open and leads with that: "the idea is flat; the order ... may still execute; if it does the account is short by up to ...". An exit whose own executions show part of it while its order row is not shown (case D) gets this record only once the idea is flat; the release does not apply to it (the broker shows its executions), and only the order's own row resolves it. | Look the exit order up at the broker, for every client (completed orders included). If it works, cancel it there: once the broker shows it ended, the bot places its stop and sends the publisher's exit once more under a new ref (`<ref>.R1`) if that exit still applies (see `EXIT_REPLACEMENT_NOT_SENT` for when it does not). The shares it may still sell are not safe to sell by hand while it may be live: a share you sell by hand can be sold a second time by it (the account would go short by up to its unfilled quantity). Once you have checked it is absent for every client and the position is intact, release it (`release`, below: `RELEASE <ref> ABSENT_AT_BROKER_ALL_CLIENTS`), or settle the intent from what the broker shows (`NOT_AT_BROKER`, `CANCELLED` or `FILLED`, below). If you already sold by hand, attribute your executions first (`attribute`, below). Any applied release, settlement or attribution takes the exit over: no replacement is ever sent for it. A settlement alone never brings protection back: after you settle the exit `NOT_AT_BROKER` or `CANCELLED` it still counts as working until the broker's own records establish that it can no longer execute (or your release takes effect), the position is confirmed and every working order on the exit side is the bot's; until then `STOP_WITHHELD_AFTER_SETTLEMENT` (below) leaves those shares to you. If the exit had been seen working after its end (`EXIT_SEEN_AFTER_ITS_END`), the bot also waits for a cancel it can confirm. If the broker lists the exit again and then hides it again, this record opens again at once. |
| `EXECUTION_EXCEPTION` with `EXIT_FOUND_BEFORE_RESEND` (default mode) | An exit held back under rule R has ended (cancelled or rejected, the broker's row shown), unfilled or in part. It is never sent again under its ref; its one replacement under a new ref (`<ref>.R1`) waits for the rest of the broker's proof: no order that is not the bot's working on the exit side, the broker's position equal to the ledger's over the reconciliation window, nothing else that could exceed what is held. The text says what is missing now and follows it. Meanwhile the stop works for what is held. It is open only while the replacement waits (not while the window is merely filling). | Remove what the text says is missing if you can (cancel your own order on the exit side, for example). If you exit by hand instead, attribute your executions (`attribute`, below): the bot then sends nothing. Acknowledge. It clears on its own when the replacement is sent or decided against (`EXIT_REPLACEMENT_NOT_SENT`), or when the idea is flat. |
| `EXECUTION_EXCEPTION` with `EXIT_REPLACEMENT_NOT_SENT` (default mode) | An exit held back under rule R has ended and no replacement is sent; the text says why: a later publisher exit of the idea was sent since and decides (`SUPERSEDED`: an order went to the broker under its ref; a later exit that was refused, halted or never sent does not supersede, so then the held-back exit's one replacement still goes once its end is proven and every check passes); the idea is flat (`IDEA_FLAT`), you completed the exit yourself (`OPERATOR_SATISFIED`: a FILLED settlement, or your attributed executions cover it, or flatten the idea) or took it over (`OPERATOR_TOOK_OVER`: any other applied settlement, release or attribution), the ended order was itself the one replacement (`ALREADY_REPLACED`: never a third order), or the check that refused the replacement (no usable quote, a netting the broker did not confirm, the account check). The stop is placed or sized for what is held. It blocks nothing. | If the publisher's exit should still be carried out for what is held, exit by hand and attribute your executions (`attribute`, below). Acknowledge. |
| `EXECUTION_EXCEPTION` with `HELD_WITHOUT_WORKING_STOP` (default mode) | The one alert for an idea's shares without a working stop of the bot's, opened on the first reconciliation cycle that finds them (an ordinary resting exit included: a resting exit commits shares but protects none). Its text leads with the shares held WITHOUT a working stop and what the bot's stop covers, then what the resting or unresolved exits may still sell (with their refs and states: the idea's own, and in a contract ideas share every other idea's exit on the same side that may still sell, named with its idea), what a hand sale beside them risks, the release by its phrase where it applies, and how to attribute a hand sale. In a contract ideas share, or when fewer shares could be sold by hand than are without a stop, it also says how many the broker holds in the contract, how many of them the bot's working orders of every idea may still sell (stops, targets, exits), and so how many you could sell by hand without an order of the bot's selling them too; when the broker holds less than the ledger it says so and asks you, if you sold by hand, to attribute that sale rather than sell again. It says that no order of the bot's may still sell them only when no exit is named and every share without a stop could be sold by hand that way. Only the end of a reconciliation cycle opens, updates or resolves it, so one stretch without a working stop is one record and one notification (its text follows the quantities, one journal row per change); a sync outside the cycle leaves it as the last cycle left it. `UNPROTECTED_POSITION` may be open beside it (the protection check's own record, blocking; it states no such count). It blocks nothing by itself. | The shares are not safe to sell by hand while an exit the text names may work: cancel it at the broker first. Release an exit the text names as releasable once you have checked that no client has it (`release`, below); attribute a hand sale (`attribute`, below). It resolves at the end of the first cycle that finds the bot's stop covering every share held, or the idea flat. |
| `EXECUTION_EXCEPTION` with `SURPLUS_EXIT_ORDER` (default mode) | An order under an exit's ref was listed working although it would carry that exit out a second time: the idea is flat, the exit had already filled (a second submission under the same ref did it), a second order was listed under that ref, or a resent exit was working beyond what the broker holds. Left alone it would sell (or buy) out of what the idea still holds, out of another idea's shares in the contract, or as a position on the other side. The bot cancels every order listed under that ref and confirms it by the broker's own order ids, at most 3 times, also when you had settled that exit `NOT_AT_BROKER` or `CANCELLED` (then the `SETTLEMENT_CONTRADICTED` alert, kind `SETTLED_INTENT_CONTRADICTED`, opens as well). A resent exit is judged beyond what is held only when the same lower position is read 3 times, at least 5 s apart, over 10 s and again on a fresh read (one empty or lagging read never cancels it), so a true excess is cancelled at least 10 s after it first shows (10 s at a 5 s cadence; a restart or a failed broker read in between starts the count again). It is told once per exit. It usually means the broker did not report an order for a while: worth knowing even when nothing is left to do. | If `SURPLUS_EXIT_CANCEL_UNCONFIRMED` is open for the same ref, the cancel is not confirmed: cancel the order by hand at the broker. If `LEDGER_REVERSAL` is open, it filled first: flatten the excess. Otherwise nothing is left to do: acknowledge. |
| `EXECUTION_EXCEPTION` with `DECLARED_FILL_FROM_EARLIER_VERSION` | A `FILLED` declaration an earlier version of the bot recorded and did not finish (`DECLARED` or `PARTIAL`). That version kept the declared part rather than the order's total, applied the broker's executions on top, and moved a declared rest the wrong way for an exit, so this version never reads such a row with its own rule: it names the row (its execution id, what still counts and what was declared), leaves its quantities alone and does not apply the broker's executions of its order while the record is open (the text says how many wait). It opens at the first sync after the upgrade; new exposure in the contract is blocked; it also names any stop or target of the bot's working for more than the broker holds. Rows an earlier version finished (`REPLACED`) get no record and are never touched. | Do the upgrade check (above). Then either settle the order's total (`settle <ref> FILLED --quantity <total> --price <avg>`, executions reported before your declaration included): accepted only if the ledger, every execution of the order applied, then agrees with the broker's position; or, once reconciliation is clean as it stands (the waiting executions aside), CLEAR it: the ledger is kept and the waiting executions replace the declaration. If neither is accepted, the earlier version left the ledger wrong: trade the difference at the broker by hand first. |
| `EXECUTION_EXCEPTION` with `ORDER_FILLS_DISAGREE` | Checked at every start: an order row of the bot whose filled quantity differs from the sum of the fills the store holds for it. Every change of the ledger keeps the two equal, so the store was changed outside the bot or damaged. The text names the order and both numbers; new exposure in the contract is blocked. | Compare the idea's ledger with the broker's executions of the order and its position; fix the account at the broker if needed; CLEAR it once reconciliation is clean. It opens again at the next start while the two differ. |
| `EXECUTION_EXCEPTION` with `SURPLUS_EXIT_CANCEL_UNCONFIRMED` (default mode) | The bot asked the broker to cancel a `SURPLUS_EXIT_ORDER` and the cancel was not confirmed. The order may still work beside a flat or smaller position and could open a position on the other side. New exposure in the contract is blocked and no stop is placed beside it. The bot asks again whenever the order is listed, at most 3 times in all. | Cancel the order by hand at the broker. The record clears only on a confirmed cancel, or once the broker no longer lists the order and shows it in its completed orders; its mere absence from the open orders never clears it. Meanwhile its remaining quantity counts as working (even when its exit has filled): no stop is sized beside it and a later close that with it could exceed the position is refused. The release does not apply to it, and the idea being flat does not clear it: if the order's completed row is past the completed orders the bot reads (6 hours by default; at IBKR at most the day) and the order is not listed again, nothing clears it: the record and the instrument's block stay for good. |
| `EXECUTION_EXCEPTION` with `EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT` (default mode) | Urgent. A publisher close (or reduce) was refused, nothing sent, because an earlier exit that may still work (its cancel unconfirmed, of unknown outcome after a lost acknowledgement, or settled by you and not yet proven ended) and this one together could exit more than this idea holds (or, at the broker, more than the contract holds) and open a position on the other side. Shares are held without a working stop. The text starts with the quantity without a stop (the same live count as the idea's alert, followed as it changes), the unresolved order with its unfilled quantity and why it counts, then the action. The publisher's exit may be missed: that is the owner's rule, to avoid an unintended reverse position. New exposure in the contract is blocked. | Check the unresolved order at the broker now, for every client; cancel it there by hand if it still works. The shares without a stop are not safe to sell by hand while that order may be live (short by up to its unfilled quantity). Once it is absent for every client, release it (`release`, below, naming the unresolved order's ref). If you sell by hand anyway, sell no more than the idea's `HELD_WITHOUT_WORKING_STOP` says could be sold by hand without an order of the bot's selling them too (in a contract ideas share, other ideas' stops may sell from the same position), and attribute the executions (`attribute`, below). It clears only when no such order counts any more (its own record cleared on broker evidence, its end proven, or your release taken effect) and the bot's stop covers every share, or when the idea is flat. A stop you place by hand does not clear it. |
| `EXECUTION_EXCEPTION` with `STOP_WITHHELD_AFTER_SETTLEMENT` (default mode) | You settled an exit (a reduce or a close) `NOT_AT_BROKER` or `CANCELLED`; protection is not restored on that settlement alone. The exit still counts as working for its unfilled quantity, so the bot's stop does not cover those shares (a reduce's stop stays at its reduced size). It stops counting, and the bot sizes or places its stop for the uncovered quantity only, once the broker shows a terminal record of each order sent under the exit's ref (none listed working), the broker's position equals the ledger's on 3 spaced reads over 10 s, and every working order on the exit side of the contract is the bot's own. This is the settled order's own record: the text leads with the settled exit and what it may still sell of what is held (held; may still be sold by the unresolved order; the count of shares without a working stop is the idea's own alert's, `HELD_WITHOUT_WORKING_STOP`), and says which condition is missing now (it is rewritten when that changes); until then another client's order or a late fill cannot be ruled out, and protection of those shares is left to you. Those shares are NOT safe to sell by hand: while the settled exit may be live it can sell a share a second time (short by up to its unfilled quantity). New exposure in the contract is blocked. | Check the exit at the broker for every client and cancel it if found. Once it is absent for every client, release it (`release`, below): the bot then needs only the position confirmed and every exit-side order its own, and places only its own stop. If you sell by hand anyway, sell no more than the idea's `HELD_WITHOUT_WORKING_STOP` says could be sold by hand without an order of the bot's selling them too, then attribute the executions (`attribute`, below). It clears when that evidence is in and the bot's stop covers every share, or when the idea is flat. While a stop or order of yours works on the exit side the bot never sizes its own stop beside it, so the record and the instrument's block stay until the idea is flat (a release does not change that); without a release the same holds when the exit never reached the broker (no order can show a terminal record) or its terminal record is older than the completed orders the bot reads (6 hours by default). |
| `SETTLEMENT_UNVERIFIED` | A settlement was applied and its contract stays blocked until the evidence below has followed it. Default mode, an exit you settled `NOT_AT_BROKER` or `CANCELLED`: it also stays while that exit may still work (until the broker shows it ended or your release takes effect), also once the idea is flat; then its text reads "the idea is flat; the order ... may still execute; if it does the account is short by up to ...". | None for an entry. For such an exit: check it at the broker for every client, cancel it if found, then `release` it (below). |
| `SETTLEMENT_CONTRADICTED` (kind `SETTLED_INTENT_CONTRADICTED`) | The broker shows a fill, a working order or a completed order for an intent you settled as `NOT_AT_BROKER` or `CANCELLED`. The fill is in the ledger as it happened, the contract is blocked and reconciliation is not clean. | Check the account at the broker: it may hold more than intended. Decide what to do with the extra position and make sure the order has ended at the broker, then CLEAR it once reconciliation is otherwise clean. |
| `MAPPING_REVOKED_OPEN_POSITION` | A position is open in a family that has lost approval. It can be exited, never added to. | Decide whether to keep or exit the position. |
| `EXIT_REPORTED_POSITION_STILL_HELD` | Only with `[interpreter] follow_confirmed_positions = true`. The publisher reported, in the past tense, being out of an idea (a "we closed" announcement, a stop-triggered report or a recap) whose close it had stated, but the ledger still holds that idea's shares. No report sent an order. The text is rebuilt from the ledger every cycle (without a new notification): the idea id, the asset code and contract, the side, the quantity held now, whether a confirmed stop works (ref and price), how many reports and the first one's ids, and what the publisher's next current instruction would do there (act on this lot; be held because several such lots exist; refer to the publisher's own open idea there; or nothing, with the key off). One alert per lot, notified once; further reports are journaled (`EXIT_REPORT_RECORDED`), not notified, and there is no re-alert on the `realert_seconds` schedule. Every report counts for each lot it names. A report counts with a caveat in the text when its clause referred to another idea of the publisher (named in the text); when, naming no month and no idea, it follows the publisher's stated close of another idea on that asset and side, later than this lot's idea's (named in the text); when it was recorded for another lot on the same asset and side too, unless it referred to this lot's own idea or names this lot's month and not the other's; or, in a futures family, when it names a month or date but not clearly the lot's own (only other contract months, several months, a date, a month after a word about time, or a month or number that is not read). Otherwise it counts plainly, also when it names no month. With only such reports, the text says the report "may concern this idea". | Compare the position with the publisher. Keep it, if the text says a confirmed stop works, and let the publisher's next current instruction act as the text says; or decide on it at the broker by hand. The alert resolves on its own once the ledger no longer holds the lot (a close the gateway executed, the stop filled); it cannot be cleared by hand. Before turning the key on, see `scripts/check_confirmed_positions.py` (docs/RUNTIME.md, "Confirmed positions"). |
| `EXIT_REPORT_CHECK_FAILED` | Only with stored exit reports: the per-cycle check of `EXIT_REPORTED_POSITION_STILL_HELD` keeps failing. One alert per failing lot (key `EXIT_REPORT_CHECK:FAILED:<idea id>`): the lot, the error type and how many of its recorded reports wait; until the check works for it, that lot's alert neither opens nor is updated nor resolves, while every other lot is handled as usual. Each failing lot is notified, and re-alerted on the `realert_seconds` schedule, on its own, so the number of messages grows with the number of failing lots. One more alert when the check fails as a whole (key `EXIT_REPORT_CHECK:FAILED`), and one when only its shared resolution step fails (key `EXIT_REPORT_CHECK:RESOLVING`: a lot no longer held keeps its recorded reports, and its alert may stay open). Orders and protection are not affected. Each is journaled when it opens and when it resolves. | Look at the service log and the runtime store (`kv` entry `exit_reports_of_held_lots`); check the held positions at the broker meanwhile. It resolves on its own at the first cycle the check works. |
| `ROLL_DUE_FLATTEN_REQUIRED` | A futures position is inside its roll window. | Flatten or roll it by a new instruction. |
| `SOURCE_FAILURE`, `PIPELINE_FAILURE` | The source or the processing of a post has failed repeatedly. The cursor does not move. | See Source outage below. |
| `SOURCE_STALLED` | The cursor has not moved during the activity window. | Check the source account and token. |
| `OPERATOR_QUEUE_UNAVAILABLE` | The operator queue is not initialised (`QUEUE_NOT_INITIALISED`), missing although the execution journal shows it was used, or present but lacking a request the execution journal records a result for, for example swapped for an empty valid file (`QUEUE_LOST`, checked at start-up and every cycle), or unreadable or corrupt (`QUEUE_UNREADABLE`). No operator request is applied; trading, exits, protection upkeep and the heartbeat carry on. | Not initialised: run `tb_operator.py init`. Lost, swapped or corrupt: restore the file from where it went; if that is impossible, move the file present aside and run `tb_operator.py init --replace-lost` (the new queue records the lost request ids it replaces, so it is accepted). Request ids are globally unique, so a new queue's requests can never be matched to old results. |
| `REVIEW_LOG_WRITE_FAILED` | The owner's private vocabulary review log (`[interpreter] review_log_path`) could not be appended: it became group- or world-readable, was replaced by something other than a regular file, or the disk refused the write. The alert carries the code and the exception type only. Trading, the journal and the heartbeat carry on; only review lines are lost. | Fix the file (`chmod 600`, restore a regular file, free space); the alert resolves on the next successful write. See `docs/RUNTIME.md`, "Vocabulary review". |
| `PRIVATE_PATH_IN_SYNCED_FOLDER` | At start, with the review log on: the review log or the private lexicon lies in a cloud-synced folder (the message names the file kind and the path class, such as `CLOUD_STORAGE`, never the path or any content). Allowed by the owner's policy; the file is copied to that provider. | Nothing required. To avoid the copy, move the review log, proposals, candidates and backups to a non-synced private directory (mode 0700) and update the config. |
| `PRIVATE_PATH_IN_OTHER_GIT_TREE` | At start, with the review log on: the review log or the private lexicon lies inside a git work tree that is not this program's repository (the message names the file kind and the class `OTHER_GIT_WORK_TREE`, never the path). Allowed by the Product Owner's decision; the file could be committed to that repository by mistake and the tool cannot prevent it. | Make sure that repository never commits the file (an ignore rule, or keep it outside the tracked folders), or move the private files to a private folder outside any git work tree (docs/RUNTIME.md, recommended layout). |
| `HEARTBEAT_STALE` / `_RESTORED` | From the watchdog: the service has stopped, or is hung. | Check `launchctl list`, the service log and the lock holder. |
| `HALT_ENGAGED` / `HALT_CLEARED` | The halt file appeared or went away. | Confirm that you meant it. |

## Operator actions (CLI `scripts/tb_operator.py`, or the *Exceptions* page)

Every action needs a note and the exact confirmation words. It is queued append-only in
`<state_dir>/operator.sqlite3` and applied by the process that holds the execution store: the
running service on its next cycle, or `tb_operator.py apply` while the service is stopped. Results
show under `tb_operator.py history` and on the page. Each request has a globally unique id (`uid`);
the execution journal records the result under that id with its target and outcome, so a request
is applied exactly once and never answered with another request's result. Your note is kept in
the queue and, with its hash, in the local execution journal, so your reasoning survives the loss
of the queue; write what you checked, never a credential or a full account number.

* `settle <ref> NOT_AT_BROKER | CANCELLED | FILLED --quantity N --price P`: declares the outcome
  of an intent whose outcome is unknown, once you have checked the broker. Applying it reads the
  broker and records the declaration; it sends, amends and cancels nothing. Protective upkeep
  (sizing or cancelling the stop to the declared position, cancels under the halt) happens in the
  service's next normal cycle, as after any broker fill. The confirmation is
  `SETTLE <ref> <outcome>`; for `FILLED` it also names what you declare,
  `SETTLE <ref> FILLED <N> @ <P>` (the price exactly as you typed it), so a mistyped size or price
  is not confirmed by habit. The ledger moves exactly
  as a broker fill would move it. A settlement is refused if the broker contradicts it: the order or
  its fills are visible, the price breaks the limit, the quantity is off, or the resulting position
  cannot match the broker's. A declared fill with no confirmed stop opens `UNPROTECTED_POSITION`.
  The contract stays blocked (`OPERATOR_SETTLEMENT_UNVERIFIED`) afterwards, never lifted in the
  call that records the settlement. After `FILLED` it lifts on the next cycle whose sync and
  reconciliation show the contract clean. After `NOT_AT_BROKER` or `CANCELLED` it lifts only when
  the core's no-trace evidence rule has been met *after* the settlement: the settle
  period (`[execution] settle_seconds`) has passed, at least `exit_no_trace_lookups` consecutive
  lookups spread over that period found no trace of the order in open orders, executions or
  completed orders (a cancelled, unfilled row confirms a `CANCELLED`), and the contract then
  reconciles clean. With the defaults that is about one settle period and three cycles. The
  reason: the broker's open-orders view can lag, so "I don't see it" on one read is not proof.
  If the order shows up later anyway, that is `SETTLED_INTENT_CONTRADICTED` (above), never a
  normal adoption; the intent's journal shows your declaration and the evidence that
  contradicted it.
  A `FILLED` declaration is recorded as declared, not as broker evidence: when the broker's own
  executions for that order arrive they replace it, so the ledger never holds both (an exit's as
  an entry's; before this change an exit's was taken twice). That holds for a declaration this
  version recorded; one an earlier version recorded is deliberately never replaced (see the check
  before the first run, above). Declare the order's
  total: executions the broker reported before your declaration count towards it. While they
  cover only part of what you declared, the declared rest still counts and the contract stays
  blocked; correct it with a new `settle <ref> FILLED` naming the true total (never below what the
  broker shows). If the broker's quantity or average price differs from your declaration,
  `SETTLEMENT_DIFFERS_FROM_BROKER` opens and alerts (blocking only for a quantity); CLEAR it once
  reconciliation is clean.
  When an exit you declared is shown over by the broker with fewer executions than you declared,
  the bot does not simply believe the executions: the shares you declared sold come back to the
  ledger only if the broker's position in the contract, read the same over the reconciliation
  window (3 reads over 10 s with the defaults), holds them without counting on another order of
  the bot's of unknown outcome in the contract having filled; then the alert above says so, and
  that the position is the whole contract's (what it holds may be another difference there). If
  the broker's position agrees with your declaration, your declaration stands (the alert says: you
  declared N, the broker's executions show M and the order over, the position agrees with your
  declaration); if the missing execution is reported later it simply replaces your declaration.
  Check the order at the broker and CLEAR the alert once reconciliation is clean. While the
  position is not confirmed yet, agrees with neither, or would hold the shares only if another
  order of unknown outcome has filled, your declaration still counts and
  `SETTLEMENT_UNVERIFIED` says why and keeps the contract blocked; it also names any stop or
  target of the bot's working for more than the broker holds, which the bot leaves working (with
  `UNPROTECTED_POSITION`) until the lower position is confirmed and then resizes, and, when the
  broker holds more than the ledger keeps, says that a share beyond it may be without a stop of
  the bot's. Check the position and the order's executions at the broker (all clients), then
  correct the settlement (`settle <ref> FILLED` with the true total) or fix the account. A
  correction that gives declared shares back is refused the same way
  (`BROKER_POSITION_HOLDS_IT_ONLY_IF_FILLED:<refs>`) while only a fill of the orders it names
  would make the position hold them: find those orders' outcome at the broker and settle them
  first. A restart starts the window again. The rule trusts the broker's position as read: reads
  that agree while all are stale (a fill missed by both the execution list and the position)
  look like a true position.
* `clear <id> LEDGER_REVERSAL | SETTLED_INTENT_CONTRADICTED | PARTIAL_GROUP |
  SETTLEMENT_DIFFERS_FROM_BROKER | DECLARED_FILL_FROM_EARLIER_VERSION | ORDER_FILLS_DISAGREE`:
  applied only if a
  sync and reconciliation made at that moment show the contract clean (the record's own line
  excepted). A `SETTLED_INTENT_CONTRADICTED` also needs the contradicting order ended at the
  broker: while it is working, or no terminal completed-orders row shows it, the clear is refused
  with `CONTRADICTING_ORDER_NOT_TERMINAL:<ref>:<state>`; cancel it at the broker first. `PARTIAL_GROUP` is here, not under `ack`: while it is open reconciliation is not
  clean, so closing it can lift other blocks and needs the same evidence.
* `ack <id> <kind>`: closes a record that blocks nothing (`EXIT_NOT_NETTED`, `EXIT_WITHOUT_QUOTE`,
  `STALE_AFTER_UNKNOWN_OUTCOME`, `MODIFY_NOT_CONFIRMED`, `PROTECTIVE_LEVEL_NOT_LOOSENED`,
  `PROTECTIVE_TARGET_NOT_REPLACED`, `EXIT_CANCELLED_TO_CONFIRM_END`, `EXIT_FOUND_BEFORE_RESEND`,
  `SURPLUS_EXIT_ORDER`, `EXIT_REPLACEMENT_NOT_SENT`).
  `ack-signal <id> <kind>` closes a held signal.
* `clear-lockout <expected account>`: forces a full reconnect through the adapter, so every
  identity check it has runs again, even if the session looks connected. It is applied only if
  that reconnect succeeds with the expected account and the same session identity the service
  last accepted (account and paper or live; a session that changed kind is never accepted by a
  typed word). Otherwise it is refused with the reason (`IDENTITY_CHECK_FAILED`,
  `BROKER_STILL_SHOWS_ANOTHER_ACCOUNT`, `SESSION_IDENTITY_NOT_ACCEPTED`, `BROKER_UNREADABLE`,
  `FULL_RECONNECT_UNAVAILABLE`) and the lockout stays. Once applied, the next cycle runs the full
  resync. The halt stays engaged. The journal (`IDENTITY_LOCKOUT_CLEARED`) states what was done:
  `mode` `FULL_RECONNECT` (the adapter reconnected, or this process opened its session after the
  lockout began) or `IDENTITY_REREAD_ONLY` (an adapter that cannot reconnect, cleared on an
  identity read alone). With `[service] lockout_clear_requires_full_reconnect = true` (the
  default) the latter is refused with `FULL_RECONNECT_UNAVAILABLE`: such an adapter stays locked
  out until the service is restarted, after which the clear is accepted on the new session.
* `release <ref>` (default exit mode only; confirmation `RELEASE <ref> ABSENT_AT_BROKER_ALL_CLIENTS`):
  you attest that an exit order is absent at the broker for every client.
  - *When it applies:* an exit (reduce or close) of unknown outcome that the bot holds back
    (`UNKNOWN_OUTCOME_EXIT_NOT_RESENT`), or one you settled `NOT_AT_BROKER` or `CANCELLED` that the
    broker has not proven ended (`STOP_WITHHELD_AFTER_SETTLEMENT`, or `SETTLEMENT_UNVERIFIED` once
    the idea is flat). Nothing else: refused `RELEASE_NOT_APPLICABLE` (with why), and always in the
    bounded mode (the paper experiments). Not for an exit whose executions the broker shows
    (part of it executed, its row not shown: it reached the broker; refused `BROKER_SHOWS_ORDER`,
    or, once those executions have aged out of the report, `LEDGER_HAS_FILLS_OF_THIS_ORDER`): its
    own row resolves it.
  - *What you must have checked first:* the order under that ref, at the broker, for EVERY client
    id (another client's order is invisible to the bot): not working, not filled, not in the
    completed orders; cancel it there if you find it working. If the broker shows anything under
    the ref to the bot, the release is refused (`BROKER_SHOWS_ORDER`). If you already sold by hand,
    attribute those executions first (an unsettled exit is settled `NOT_AT_BROKER` by the release,
    which is refused while the ledger and the broker disagree).
  - *What the bot does next, and when:* nothing in the call itself (it sends, amends and cancels
    nothing). In the following cycles it still needs the broker's position equal to the ledger's
    on 3 spaced reads over 10 s, counting only reads made after your release (the call's own read
    comes just before it, so the first counted read is the next cycle's), every working order on
    the exit side to be its own, and nothing under the ref; then (journal
    `ATTESTED_EXIT_RELEASED`, at the defaults and the 5 s cadence in the cycle about 15 s after
    the one that applied the release: about one cycle more than 10 s) the exit stops counting:
    the bot places or sizes ITS OWN STOP for
    the uncovered shares (nothing when the idea is flat), the instrument's block lifts on its usual
    evidence, and a later publisher exit is processed normally.
  - *What it never does:* send the exit again, send any replacement, or place any order other
    than the bot's own protective stop. An applied release takes the exit over: rule R's one
    replacement is never sent for it, even if the broker shows the order's end later
    (`EXIT_REPLACEMENT_NOT_SENT`, `OPERATOR_TOOK_OVER`). A second release of the same exit is
    refused (`ALREADY_RELEASED`).
  - *What can still go wrong:* you were wrong and the order was live for a client you did not
    check. If it shows at the broker later, the release is void for good (`ATTESTATION_VOID`) and
    `SETTLEMENT_CONTRADICTED` opens. If it FILLS after the bot's stop is back and the price reaches
    the stop before the fill is reported, both sell: the account goes short by the exit's quantity
    (`LEDGER_REVERSAL` opens; flatten the excess by hand).
* `attribute <idea> <exec_id>=<qty>,...` (default exit mode only; confirmation
  `ATTRIBUTE <idea> <exec_id>=<qty>,...` with the ids sorted): after you exited by hand, you
  allocate the broker's own executions to one idea.
  - *When it applies:* executions of YOUR OWN order at the broker (not one of the bot's refs), in
    the idea's contract, on its exit side (a sell for a long idea), still in the broker's
    executions (at IBKR: today's). Quantity: what THIS idea gets of that execution, in total; one
    execution may be split between two ideas in the same contract, one request per idea.
  - *What you must have checked first:* the execution ids and quantities in the broker's own
    executions, and which idea the sale was for. Each (execution, idea) can be allocated once and
    never changed: a second request for the same pair, any quantity, is refused
    (`EXECUTION_ALREADY_APPLIED`), as is anything beyond the execution's quantity
    (`EXECUTION_ALREADY_APPLIED`), beyond what the idea holds (`ATTRIBUTION_EXCEEDS_IDEA_POSITION`)
    or that would move the ledger away from or past the broker's position
    (`ATTRIBUTION_NOT_SUPPORTED_BY_POSITION`).
  - *What the bot does next, and when:* the ledger moves at once, at the broker's own price and
    time, each fill once. The next cycle reconciles protection: the stop is cancelled if the idea
    is flat, sized to what is held if part is left; what was blocked only by the disagreement
    between the ledger and the broker clears. An applied attribution takes over the idea's exits
    held back under rule R: no replacement is sent for them (`OPERATOR_SATISFIED` when your
    executions cover the exit or flatten the idea, else `OPERATOR_TOOK_OVER`).
  - *What it never does:* send, amend or cancel anything in the call; touch another idea's ledger.
  - *What can still go wrong:* an exit of the idea whose outcome is unknown, or that you settled,
    may still work at the broker after the idea is flat: if it fills, the account is short. Its
    record stays open and blocking and says so; check it for every client, cancel it if found,
    then `release` it. In a contract two ideas share, attribute soon after the sale: once the
    reconciliation window has passed (about 10 s), the bot cuts the other idea's stop to what the
    broker's lower position leaves it (its alert opens); after your attribution, once the broker
    and the ledger agree again over the window and nothing unresolved may sell those shares, that
    stop comes back at exactly what the idea holds. Attributing to the wrong idea leaves both
    ledgers wrong while their sum agrees with the broker.
* Never operator-clearable, because only evidence resolves them: `UNPROTECTED_POSITION`,
  `HELD_WITHOUT_WORKING_STOP`, `PROTECTION_UNVERIFIED`, `EXIT_SEEN_AFTER_ITS_END`, `ENTRY_REMAINDER_NOT_CANCELLED`, `BROKER_STATE_UNKNOWN`,
  `BROKER_RECONNECT_PENDING`, `OPERATOR_SETTLEMENT_UNVERIFIED`.

## Recovery

* **Crash:** launchd restarts the service. On start it looks up every intent of unknown outcome. An
  intent that was recorded but never sent is sent only if it is still fresh, otherwise it is
  REFUSED. A post processed but not committed replays as a duplicate, so no second order is placed.
  Check the *Exceptions* page.
* **Reboot:** the same. Then confirm a fresh heartbeat, the broker session `CONNECTED` and a clean
  reconciliation.
* **Broker restart** (TWS restarts daily): the probe fails, `BROKER_FAILURE` fires and every OPEN
  and ADD is refused. The service reconnects on a bounded backoff (cadence × 2ⁿ, capped at
  `max_backoff_seconds`) and re-runs the adapter's identity checks. A full sync and a reconciliation
  with nothing unexplained must succeed before new exposure is allowed. Fills, cancels and expired
  DAY orders from the gap are adopted from broker evidence and reported in `BROKER_RECONNECTED`.
  If the session drops again while the resync is still waiting, that is a new outage: it is
  reported (`BROKER_FAILURE`, `BROKER_SESSION_LOST`), the session goes back to `DISCONNECTED`,
  exposure stays blocked, and the next reconnect reports everything adopted since the last report.
* **Source outage:** nothing is consumed and the cursor stays put. Once the source is back, posts
  run in order, and stale ones are held by the freshness gate.
* **A post that always fails:** `PIPELINE_FAILURE` repeats and every later post waits behind it,
  exits included. Engage the halt, read `POST_PROCESSING_FAILED` in the service events (identifiers
  only), fix the cause, restart. Never skip the post by editing the cursor.

## Daily checklist

1. The heartbeat is fresh and the session is `CONNECTED` (*Exceptions*, Status).
2. Reconciliation is clean and every position shows `CONFIRMED` (*Execution*).
3. There is no open alert, or each has an owner.
4. There is no unresolved intent. Any older than the settle period: check the broker and settle it.
5. After the TWS restart, `BROKER_RECONNECTED` has appeared and its list matches the broker.
6. The halt is in the state you intend.

## Never

* Never delete, edit or copy the execution store, the replay store, the runtime store (the
  cursor) or the operator queue, and never run two copies of a state directory.
* Never edit the source cursor to skip a post.
* Never settle an intent without having looked at the broker yourself.
* Never place an order at the broker by hand under a `TB-` ref.
* Never clear a halt or a lockout you do not understand.
* Never put credentials, tokens or source text in the repository or in a config committed to it.
