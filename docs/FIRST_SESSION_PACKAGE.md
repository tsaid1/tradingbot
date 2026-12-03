# The first supervised session of `paper-portfolio-1`: the owner's script

This is the script for the first session at the broker. It gathers everything the independent
reviewer said that session must show (his C10, in rounds 1, 2, 4, 5 and 6 of the review of the
paper portfolio session), together with what the broker must support from the phase-1 hand-back's
section 2.

Nothing here is authorized to run. The session runs only after you approve the campaign. Every
result so far comes from a fake broker, and the count of thirty-six round trips means nothing until
this session has shown the items below.

**This file is versioned.** Your approval names it by its digest at the commit you approve:
`shasum -a 256 docs/FIRST_SESSION_PACKAGE.md`. A session follows only the version the approval
names.

The runbook is `docs/RUNTIME.md`, "Paper portfolio mode", with its two runbooks: running the
campaign, and a sale by hand. This script follows them and adds, for each item:
- what you do;
- what the product prints or journals, and how you read it;
- what counts as shown;
- what stops the session.

## How you read what the product journals

One command reads everything the items below rely on. It opens nothing for writing, so you can run
it while the service runs:

    PYTHONPATH=src python scripts/paper_portfolio_count.py --state-dir <runtime state dir> --evidence

It prints, idea by idea (the session's own events first), in the order they were written:
- the evidence records: `PAPER_PORTFOLIO_EVIDENCE_CLOSE_READ`, `..._STOP_CANCEL_READ`,
  `..._STOP_SHRINK_READ` and `..._OPENING_SLACK`, each with its numbers;
- the service's events the items name, such as `PAPER_SESSION_INPUTS`, `PAPER_PORTFOLIO_SIZED`,
  `PAPER_PORTFOLIO_RECONCILED`, `PAPER_SIBLING_SECURED` and `BROKER_RECONNECTED`;
- the execution core's events, such as `SUBMIT`, `ACK`, `FILL`, `PROTECTIVE_CANCELLED`,
  `PROTECTIVE_STOP_REPLACE_SUBMIT` and `EXIT_PRICED_AFTER_NETTING`.

Add `--json` for the records as data. The same script with `--held` lists each idea held and its
orders' references, and with no option prints the count.

**What can still be lost.** The evidence of a cycle is journaled by that cycle's end. A cycle the
service did not finish, because of a crash or a kill between a decision and its cycle's end, leaves
no evidence. Write down in TWS what such a cycle did.

## Part A. Before EVERY campaign day: the checklist

Tick every line before you start the service on any campaign day. One line not ticked: do not start.

1. **The build record.** This checkout's commit is recorded in `paper-portfolio-1.evidence`. The
   checkout is clean, with no cache and no bytecode. A start that prints `BUILD REFUSED` stops
   here.
2. **The mapping's digest.** The committed `config/paper_portfolio_1.toml` is the one whose
   SHA-256 the code pins (`PORTFOLIO_MAPPING_SHA256`). The start prints it among the session
   inputs.
3. **The campaign's balance.** The campaign journal was created once
   (`scripts/ibkr_paper_init_journal.py --campaign-balance`) with the net liquidation you approved.
   The account's net liquidation in TWS today is within a tenth of it. If not, every opening is
   held.
4. **The quote-age limit.** The runtime config's `max_quote_age_seconds` is the value your approval
   names (item 4 below decides it).
5. **The cycle cadence.** The runtime config's `cadence_seconds`, as your approval names it. A
   part-filled close lacks a stop for the exit's life plus up to one cycle.
6. **The lookup horizon.** The runtime config's `lookup_horizon_seconds`, as your approval names
   it.
7. **The gateway's caps.** The family's terms in the committed mapping are the floor terms. The
   sizer sets each opening's size, and nothing the sizer did not size can pass the gateway.
8. **The laptop.** On mains power, lid open, sleep off for the whole session. A sleeping laptop
   watches nothing.
9. **No other API client on the route.** No other program trades the route's fund in this account
   while the campaign runs. Its fills would read as sales by hand.
10. **NO EXECUTION IN THE ROUTE'S CONTRACT EARLIER THE SAME DAY.**
    - That means no execution by hand, by any other client, or by any other experiment; the staged
      experiment paper-test-1 trades the same fund.
    - At its start the session reads the day's executions. Any execution that is not the
      experiment's own reads as a sale or a purchase by hand, and holds new exposure. A purchase
      by hand holds it for good.
    - Check the day's trades in TWS before you start. If there is one, do not start the campaign
      that day.
11. **TWS.**
    - The paper account is logged in, and this week's full login is done.
    - The daily restart is set outside the regular session.
    - The clock is synchronised (network time on).
12. **The account on the campaign's first day.** No position in the route's fund, and no working
    order of any experiment.
13. **Watching.** The heartbeat watchdog runs in a second terminal (`scripts/tb_watchdog.py`, as
    the runbook shows). The alert channel is watched for the whole session (the list in "Stop the
    session at once" below).
14. **The replay file.** Private (mode 0600), your own, holding only this session's posts.

## Part B. Before the campaign: shown once, on an earlier day

### B1. TWS reports a manual execution to this order client

This must be shown **before the campaign**, never in the campaign's contract. If it fails there,
trading in that contract ends for the campaign on its first day.
- **You do:**
  - On a day before the campaign, with the service stopped, make one tiny manual trade in TWS in a
    contract the campaign does not trade. For example, buy one share of a fund the mapping does
    not route, then sell it.
  - Then read the day's executions as the order session's client id sees them (the client id of
    the private order config).
- **The read-only tool:** no tool in this repository reads the executions today.
  - The read-only adapter (`IbkrSession`) has no executions request.
  - The order session reads them, but only as an order session.
  - **This step needs a read-only executions reader before it can be done, and until it is shown
    the campaign must not start.** Building that reader is a change to the read-only adapter,
    outside this experiment's code, and is the lead's to decide.
- **Shown when:** both of your manual executions appear under that client's read, with their
  execution ids.
- **If they do not appear:** TWS may report other clients' executions only to its master client.
  - In TWS's API settings, set the "Master API client ID" to the order config's client id.
  - Repeat the session's start checks with it set (start the service once on the paper account and
    see the start pass), and read the executions again.
  - Only when they appear may the campaign begin. A sale by hand (the runbook) relies on this.

## Part C. What your approval of the campaign names

- the digest of this file (above);
- the build record (its commit);
- the session inputs the start prints (`PAPER_SESSION_INPUTS`): the digests of the runtime config,
  the lexicon, the replay file and the mapping;
- the portfolio mapping's digest, and that `config/paper_portfolio_1.toml` carries
  `approved = true` with the placeholder approver the merge accepted;
- the campaign's balance in the campaign journal's header;
- `max_quote_age_seconds`, `cadence_seconds` and `lookup_horizon_seconds`;
- the gateway's caps as the sizer sets them, so that they never bind before the rules;
- for item 4: the minimum room and the minimum slack that count as shown. Proposed: a room of one
  second at the limit you fix, and a slack of one second. Your approval may name others, and the
  session judges by the ones it names.

## Part D. The script

Run the items in this order. Some need a publisher's post, and some need a day boundary. Write down
what you saw against each item.

### Stop the session at once, whatever item you are on

Stop if any of these happens:
- a `PAPER_HALT` you did not set;
- a lockout (`BROKER:IDENTITY`, `BROKER:PORTFOLIO_CONTRACT_CHANGED`);
- `PORTFOLIO:RUNAWAY_PROTECTION`;
- `PORTFOLIO:SELLS_EXCEED_POSITION`;
- `PORTFOLIO:ALLOCATION_NOT_JOURNALED`;
- any `PORTFOLIO:SALE_BY_HAND` you did not cause: another client traded the route;
- an `UNPROTECTED_POSITION` that the next cycle does not resolve;
- `FAILURE:broker` for more than a few cycles (nothing is watched then);
- `HEARTBEAT_STALE`;
- the laptop sleeping.

Then follow the runbook. Protect or close in TWS as it says, in its order, and never place a stop of
your own beside one of the bot's.

### 1. The start and the contract

- **You do:** start the service before the open (`scripts/run_service.py --config <paper runtime
  config>`), then the watchdog.
- **The product prints:** "service running (paper mode: ORDERS on the paper account of experiment
  paper-portfolio-1)", and "paper session inputs (SHA-256): …".
- **You read** (`--evidence`, the session's block): `SERVICE_START` and `PAPER_SESSION_INPUTS`.
- **Shown when:**
  - the printed inputs are the ones your approval names;
  - the route's contract resolves to exactly one contract id;
  - on every later day the same id is confirmed (no `ContractChanged`).
- **Stop if:** `BUILD REFUSED`, any refusal to start, `ContractChanged`,
  `PORTFOLIO_BALANCE_UNKNOWN` or `PORTFOLIO_BALANCE_OUT_OF_TOLERANCE`.

### 2. The balance

- **You do:** note the account's net liquidation in TWS at the start, at each opening and at the
  close.
- **You read:** `PAPER_PORTFOLIO_SIZED` for each opening, with the units each bound allows. The
  balance's level is never journaled; it is your number to read in TWS.
- **Shown when:**
  - the account summary reports `NetLiquidation` in USD;
  - the sizer's units match what your net liquidation implies: an idea's notional at most a tenth
    of it, its risk at most a quarter of one percent, in lots of twelve;
  - you know how the number moves through the day.
- **Stop if:** the product holds an opening for the balance while TWS shows it inside the tolerance.

### 3. The first opening: a bracket, and its group on the wire

- **You do:** let the publisher's first opening go through. It is a bracket: a DAY limit buy, a GTC
  stop, and a GTC limit target if the post states one.
- **You read:** the idea's block: `SUBMIT`, `ACK`, `FILL`, `PAPER_PORTFOLIO_SIZED`, and
  `PAPER_PORTFOLIO_EXPOSURE_LIFTED` once the broker lists the stop working.
- **Shown when:** in TWS, the parent is DAY and the children are GTC. The stop and the target share
  one one-cancels-all group of type 1 ("cancel with block").
  - The listing of the acknowledgement already shows the group and type 1 on both children.
  - The same holds after the parent fills, after an amendment (item 7), after a reconnect (item 8)
    and overnight (item 6).
- **Stop if:** the broker echoes the children without the group or with another type. Then every
  stop amendment of an idea with a target is refused. Open nothing more, and follow the runbook
  for the idea.

### 4. The read ages, against the room at the limit you will fix

- **You do:** let several openings and several publisher closes go through, with a target where the
  posts give one.
- **You read:** the idea's block:
  - `PAPER_PORTFOLIO_EVIDENCE_CLOSE_READ` (the close's own read; its age measured just after the
    check, never smaller than the one judged);
  - `PAPER_PORTFOLIO_EVIDENCE_STOP_CANCEL_READ` (the stop's read immediately before its cancel, its
    age as judged);
  - `PAPER_PORTFOLIO_EVIDENCE_OPENING_SLACK` (each frame of an opening, its slack against the send
    deadline, measured just after the check);
  - each record's `room_seconds` or its slack.
  - A check that refused journals what it did instead (for example
    `PORTFOLIO_QUOTE_STALE_AT_STOP_CANCEL`, "was … s old").
- **Shown when:**
  - for each close, its two reads' ages agree within a tenth of a second (the same anchor);
  - the smallest `room_seconds` of the session is at least the minimum room your approval names, at
    the limit you fix;
  - the smallest `slack_ms_measured_after_the_check` of the last frame of each opening is at least
    the minimum slack your approval names.
  - On the fake the ages were about two seconds (0.9 s of room at a three-second limit, 2.9 s at a
    five-second one) and the slack about 1.9 s.
- **Stop the session if:**
  - any record's room or slack is below the minimum your approval names;
  - a close is refused at the stop's pre-cancel read while TWS shows a live market;
  - an opening is refused for its send deadline (`ENTRY_SEND_DEADLINE`).
  - Fix no limit until the minimums are met.

### 5. The pair: the broker cancels the sibling

- **You do:** let an idea with a target reach its target, or its stop.
- **You read:** the fill, then `PAPER_SIBLING_SECURED` once the sibling reads Cancelled. The binding
  waits two seconds for the broker, then cancels the sibling itself.
- **Shown when:**
  - the broker itself cancels the sibling (the group, type 1), observed in TWS and timed;
  - never both exits filled;
  - the sold idea is flat, and the next reconciliation is clean.
- **Stop if:** `PAPER_SIBLING_NOT_SECURED`, a `PAPER_HALT`, or both exits filled.

### 6. Overnight protection (above all)

- **You do:** keep an idea held across the close and into the next day, the service running.
- **You read:** the next day's start, the reconciliation (`PAPER_PORTFOLIO_RECONCILED`, clean), and
  no `UNPROTECTED_POSITION`.
- **Shown when:**
  - the GTC stop (and target) stays working through the session's end, overnight, through TWS's
    daily restart and across days;
  - after every reconnect it is listed again under the same order id, client id, order reference,
    parent id and group, PreSubmitted or Submitted, never Inactive;
  - it does not trigger outside regular hours, and works again from the next open;
  - the paper account does not cancel a GTC order on its own.
- **Stop if:** a stop missing or Inactive. The product alerts `UNPROTECTED_POSITION` and holds new
  exposure. Follow the runbook.

### 7. Amendments, from a later session

- **You do:** let the publisher raise an idea's stop on a day after the opening.
- **You read:** the core's amendment of the stop (`PROTECTIVE_RESIZED` or the amendment's
  `SUBMIT`), then the listing.
- **Shown when:**
  - a new session that knows the stop only from the broker's listing amends its price, and its
    quantity up and down;
  - the broker's listing confirms the new values, with the same id, group and type;
  - a lone stop that the broker grouped can still be amended.
- **Stop if:** an amendment refused for the group, or not confirmed by the listing.

### 8. A reconnect with both ideas listed

- **You do:** with two ideas held, let TWS's daily restart happen while the service runs, or, if
  your approval allows, a planned short network loss.
- **You read:** `BROKER_RECONNECT_ATTEMPT`, `BROKER_RECONNECTED`, a clean
  `PAPER_PORTFOLIO_RECONCILED`, and no exposure halt left.
- **Shown when:**
  - both ideas' orders are listed again, unchanged;
  - the day's executions are reported again after the reconnect;
  - new exposure is allowed only after the resync.
- **Stop if:** a lockout, or a stop not listed again.

### 9. Several brackets in one contract, and a reduction

- **You do:** let two ideas be held in the contract, each with its own pair. If the publisher
  reduces one, let it.
- **You read:** each idea's own block. For the reduction: the stop and the target shrunk
  (`PAPER_PORTFOLIO_EVIDENCE_STOP_SHRINK_READ` for the shrink's read), then the sale.
- **Shown when:**
  - the broker keeps the two pairs apart;
  - the reduced idea's stop and target are shrunk before its sale;
  - the other idea's orders are never touched.
- **Stop if:** an order of the other idea changed, or `PORTFOLIO:SELLS_EXCEED_POSITION`.

### 10. Large orders, part fills

- **You do:** nothing special. Openings are sized in hundreds of shares.
- **You read:** each `FILL` once. The stop is sized to what has filled.
- **Shown when:** an order of hundreds of shares fills whole or in parts, every part journaled once,
  and the stop covers exactly what is held.
- **Stop if:** a fill journaled twice, or a stop above or below what is held.

### 11. Executions, positions and order ids across days

- **You do:** nothing special; read at the next start.
- **You read:** the start, and the day's executions in the campaign journal (one line per
  execution).
- **Shown when:**
  - the broker reports the current day's executions only, and the campaign journal carries the
    earlier days';
  - every execution id stays the same;
  - the position read catches up with the fills (its lag noted);
  - after a restart the next valid order id is above every id the campaign journal holds.
- **Stop if:** a start refused for a disagreement you cannot explain (`POSITION_DISAGREEMENT`).

### 12. An edit in TWS keeps the order's identity

This item comes before any hand action that relies on it (item 13).
- **You do:**
  - First set the HALT, as the runbook's sale by hand says, and only when no sale of the bot is
    working.
  - Then edit, in TWS, the TARGET of one held idea alone: lower its quantity by one lot.
  - Read the listing back before the stop is touched.
  - Then remove the HALT with the service stopped, and start the service again. The next cycle
    sizes the target back.
- **Shown when:** after the edit the broker lists the target under the same order id, the same
  reference, the same group and type 1.
- **Stop if:** any of them changed. Do no hand action in the campaign: the pair's netting would fail
  in the middle of a hand sale, and its exits be refused.

### 13. A sale by hand, attributed the same day

Only after Part B1 and item 12 are shown.
- **You do:** a small sale by hand of one idea, exactly as the runbook's five steps say: the HALT
  first, the stop reduced in TWS, the sale, the attribution the same day.
- **You read:**
  - "Sale by hand not settled";
  - your execution among the product's executions;
  - the attribution applied (`PAPER_PORTFOLIO_ALLOCATION_JOURNALED`).
- **Shown when:** the attribution is applied the same day, and the ledger, the campaign journal and
  the broker agree.
- **Stop if:** your execution is not reported. Then trading in that contract has ended for the
  campaign (the runbook, "When trading in a contract has ended"). Do no further sale by hand.

### 14. A clean reconciliation after each round trip

- **You do:** nothing; read after each idea ends.
- **You read:** `PAPER_PORTFOLIO_RECONCILED` after the idea's end. The count (the script with no
  option) counts the round trip only when that reconciliation is clean, or when the broker's
  position read caught up: the first clean one after the end, with no other trade in between.
- **Shown when:** every round trip ends with a clean reconciliation, and the count shows it.
- **Stop if:** a reconciliation that stays not clean.

### 15. A refused close: observed if it happens, proven on the fake

- **No method makes a quote unusable at the right moment on the real feed** without a seam in the
  product, and that would itself be an order-path change needing review. So this item is not
  forced.
- **If a close is refused during the campaign, record:**
  - which reasons it gave;
  - whether the stop was kept (the same id; `PAPER_PORTFOLIO_STOP_KEPT_QUOTE_STALE` when it was the
    age);
  - or placed again (`PROTECTIVE_STOP_REPLACE_SUBMIT`);
  - how long TWS showed the shares without a stop. The product journals no time for the stop
    placed again; time it in TWS.
- **Proven on the fake:** the stop kept with 0 s without one when the quote goes stale between the
  two cancels; the stop placed again after about eight seconds when the price after the cancels is
  unusable.
- After a refused close the bot does not act on that idea again. You finish it by hand when you
  choose (the runbook, which needs Part B1 shown).

## Part E. Not forceable: record them if they happen

- **A part-filled close.** Record its window at the broker: the exit's life plus up to one cycle
  with only a limit sale working.
- **An execution correction.** The broker re-reports an execution under a corrected id. Record that
  it is counted once (the ledger, the campaign journal and the broker still agree), or that none
  came. A ledger that shows an idea flat or short while the broker holds it: the flat idea's stop is
  judged, never skipped, and the stop stays. Stop and close by hand as the runbook says.
- **The floor's stop placed again.** Time it in TWS; the product journals no time for it.

## Part F. After the session

- Keep the runtime's state directory, the order state directory, the campaign journal and the
  evidence.
- Write down, item by item, what was shown and what was not. The count of thirty-six starts to
  mean something only when Part B1 and items 1 to 14 are shown.
- The limit of item 4 is fixed only on the measured ages, at the minimums your approval names.
