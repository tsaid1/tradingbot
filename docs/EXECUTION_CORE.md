# Execution core

`src/tradingbot/execution/` turns gateway-approved actions into broker orders and keeps the follower
ledger in line with what the broker actually filled. It runs against `SimBroker` only. There is no
network code and no real broker in this package. A real Interactive Brokers paper adapter can be
added later by implementing the same `Broker` protocol, and that adapter needs its own safety
review (AGENTS.md rule 1).

## The model

```
SourcePost -> PaperEventReplay.process  (gate_source, gate_action, atomic groups, once-only)
                 | group approved in full
                 v
           _execute_group  --(BrokerEventReplay only)-->  ExecutionCoordinator.execute
                                                             | write-ahead intent (SQLite)
                                                             v
                                                           Broker  (SimBroker now, IBKR next)
                                                             | executions / open orders
                                                             v
                                       follower ledger  <- fills only  -> replay ideas overwritten
```

* **Authority stays in `validator.py`.** `execute()` raises `ExecutionRefused` unless it is given an
  APPROVE `GateDecision`, and it sizes every order with `validator.fill_quantity`. Its own checks are
  execution preconditions that the gateway cannot see. They can refuse an order but never approve
  one:
  * the broker's own quote: quality `LIVE` (configurable), not stale, not crossed, positive, and
    inside the policy collar `max_price_deviation_pct` around the action's entry reference. The
    collar is a rejection boundary only (owner, 12 November 2026): an explicit entry or add is a
    limit at the publisher's stated entry price itself, snapped to the tick never past it (a buy
    limit down, a sell limit up), so a buy whose ask is above the stated price rests at it; it is
    never lifted to the collar. An entry stated as a range reaches the action as its first entry
    value (the lower bound of "88.38-88.42"), so the buy limit is never above the stated maximum.
    An anchored entry sends the gateway's limit, the fresh executable quote side inside the
    owner's anchor limits.
  * **The life of an entry order** (lead's decision, 12 November 2026): an unfilled entry never
    outlives the validity of its signal, and never outlives the publisher's own exit. An entry or
    add is sent at the stated price or the anchored quote and may rest. Every normal `sync()`
    (each service cycle, and the first after a restart) cancels, and confirms through the same
    cancel-and-confirm path as the halt and the pre-exit netting, any OPEN or ADD still working
    once its source post is older than `max_intent_age_seconds` (for an anchored entry the
    smaller of that and the anchor's `max_signal_age_seconds`), measured from the post's
    publication with the service clock; at exactly the limit it is still valid. It ends
    `CANCELLED` with `ENTRY_EXPIRED_UNFILLED`, journaled. A partial fill keeps its position and
    its protection sized to what filled; only the remainder is cancelled. It is never resent or
    re-priced. An unconfirmed cancel opens `ENTRY_REMAINDER_NOT_CANCELLED` (the instrument is
    blocked, the alert fires) and is retried at the next sync. A follow-up on an idea whose entry
    is still working and wholly unfilled (the ledger holds nothing yet, so the gateway alone would
    hold it with `REFERENCED_ACTIVE_IDEA_NOT_FOUND`) is seen by the broker-backed replay before the
    gateway: the entry is cancelled and confirmed first; a CLOSE or REDUCE is then recorded
    `CANCELLED` with `ENTRY_CANCELLED_BEFORE_FILL` (nothing else is sent); any other follow-up (a
    stop or target change, an add) is held (`ENTRY_CANCELLED_BEFORE_FILL`,
    `FOLLOW_UP_ON_UNFILLED_ENTRY`); a resting bracket is never amended. If the entry filled before
    its cancel took effect, the follow-up is gated on what is held, as before; after a partial fill
    a CLOSE cancels the remainder and closes what is held (pre-exit netting). Real-broker binding:
    before any resting entry is possible at a real broker, the expiry must also be enforced
    broker-side (the order module today sends day orders); that is outside this change.
  * exposure caps: `MockPolicy.max_instrument_exposure_usd`, which defaults to `max_notional_usd`,
    and `max_aggregate_exposure_usd`. Per contract the larger of the ledger's and the broker's
    position counts (a broker-only position counts too), valued at quantity x the usable quote's
    midpoint x the contract multiplier, at cost when there is none. Every entry or add that is not
    terminal (recorded, of unknown outcome, PreSubmitted or working) adds its full intended
    quantity at its limit x multiplier, less what it has already filled into the ledger. The
    per-idea `max_notional_usd` is enforced again with the multiplier (`NOTIONAL_LIMIT`), which
    the gateway cannot see. Unreadable broker positions refuse the entry.
  * no open exception in the instrument of a blocking kind (`INSTRUMENT_BLOCKED_<KIND>`):
    `LEDGER_REVERSAL`, `ENTRY_REMAINDER_NOT_CANCELLED`, `UNPROTECTED_POSITION`,
    `PROTECTION_UNVERIFIED`, `ENTRY_STATE_UNKNOWN`, `OPERATOR_SETTLEMENT_UNVERIFIED`; and no entry
    or add of unknown outcome in the instrument (`UNRESOLVED_ENTRY_IN_INSTRUMENT`).
  * no open `BROKER_STATE_UNKNOWN` (see Broker reads below) or `BROKER_RECONNECT_PENDING` (the
    runtime service's session policy): OPEN and ADD refuse with `BROKER_UNREADABLE`.
  * one net position per contract: an OPEN on the opposite side of an open or pending idea in the
    same contract is held by `BrokerEventReplay` (`HOLD`, `OPPOSITE_IDEA_IN_SAME_CONTRACT`) and
    refused by the coordinator. A publisher reversal is a CLOSE followed by an OPEN.
  * the contract's tick and size rules (see Instruments).
  * the account identity, when `ExecutionConfig.expected_account` is set (the runtime service
    requires it).
  * the halt file, checked right before every submit or amend. It defaults to
    `~/.local/state/tradingbot/HALT` and can be overridden with `TRADINGBOT_HALT_FILE`.
* **One coordinator per store.** The coordinator takes an exclusive `flock` on
  `<execution store>.lock` for its whole life. A second coordinator on the same store, in this
  process or another, refuses to start with `ExecutionStoreLocked` (`run_service.py` exits 2), so
  no other process's `recover()` can resend this one's recorded intent. The OS releases the lock
  when the process dies.
* **Idempotency key.** `order_ref = "TB-" + sha256(source_id, revision, action_id)[:20]`. Protective
  children are `<ref>.STP` and `<ref>.TGT`. The broker stores the ref and returns it on every
  order, fill and open-order row (IBKR `Order.orderRef`).
* **Follower ledger** (`exec_positions`). It moves only in `ExecutionStore.apply_fill`, once per
  broker `exec_id`. Stop triggers, partial fills and fills from a recovered order all arrive through
  the same `sync()` path. The `stop_price` on an idea changes only after the amendment is seen at
  the broker. An exit fill larger than the position is recorded exactly as it happened; the ledger
  stops at zero, the idea becomes `REVERSED`, and a `LEDGER_REVERSAL` exception opens in the same
  transaction. `sync()`, `execute()` and `process()` keep working; new exposure in that instrument
  is refused until a human resolves the exception.
* **Broker reads (review F1).** `sync()` reads executions, open orders, completed orders and
  positions. If any read fails (there, in a lookup, a protection check or an exposure check), every
  open position's protection becomes `UNKNOWN`, a `BROKER_STATE_UNKNOWN` exception opens, and
  OPEN / ADD are refused until a full sync succeeds, which resolves it. `recover()` raises
  `BrokerUnreadable` instead of swallowing a failed sync. The service's broker probe exercises all
  four reads before it touches the source.
* **Protection is confirmed, not assumed.** After every fill, `sync()` sizes the idea's working
  stop and target to the *cover*: the ledger quantity less every non-terminal REDUCE / CLOSE
  (recorded, unknown outcome or working, less what it filled). It cancels them when the cover is
  zero or the idea is flat. Every applied fill resets the idea's protection to `UNKNOWN`. It
  becomes `CONFIRMED` only when (1) a successful `open_orders()` read shows a working (not
  PendingCancel) STP on the protective side covering exactly the cover at exactly the ledger's
  stop price, and (2) a successful `executions()` read made after it shows no fill on the idea's
  orders that the ledger has not applied. A PreSubmitted stop counts only once its parent's own
  fills are applied. A read that fails opens `PROTECTION_UNVERIFIED`. A stop that is missing,
  short, on the wrong side or at another price (`STOP_PRICE_MISMATCH` in the detail) opens
  `UNPROTECTED_POSITION`. Either way the outcome is `EXCEPTION`, not `EXECUTED`, and new exposure
  in the instrument is blocked. `EXITING` means everything held is committed to working exits and
  no stop works beside them.
* **Cover follows the broker's position, asymmetrically (review N1).** Upward, a protective
  order is never placed or sized above what the broker shows held in the contract (each idea's
  share of the broker's position on its side, less the working exits), so cover grows only once
  the ledger and the broker both show it; when the positions cannot be read nothing is sized up.
  Downward, cover is never reduced below the ledger, or cancelled, on a position read alone: only
  as far as qualifying executions explain (review P1: exit side for the idea, in the contract,
  not applied by the ledger, executed by the broker's own timestamp after the idea's last fill or
  settlement, never attributed before, each attributed once to one idea and journaled
  `EXECUTION_ATTRIBUTED`, and together capped at the ledger/broker gap), or to the lower position
  once `exit_no_trace_lookups` consecutive successful reads spread over
  `settle_seconds` all show it (a failed read restarts that run, and is never a quantity). Until
  then the working order stays as it is. Whenever the broker's position differs from the ledger,
  in either direction, `UNPROTECTED_POSITION` opens with `BROKER_POSITION_DIFFERS`, it is alerted,
  and new exposure in the contract is blocked. A broker holding more than the ledger is covered
  only for the ledger's quantity; the excess is reconciliation's unexplained `QUANTITY_MISMATCH` /
  `UNEXPLAINED_BROKER_POSITION` (a stop the system invented for it would be an order no one
  approved). The trade-off: an oversized stop risks a small reversal if it triggers before the
  discrepancy is resolved; a missing stop risks an unbounded loss on what is really held; so cover
  is reduced only on corroborated evidence, and an operator is alerted immediately in either case.
* **Stop-outs (review F2).** Once a protective stop has filled for an idea, or the idea is closed,
  every working remainder of its entry and add orders is cancelled and the cancel confirmed
  (`ENTRY_REMAINDER_CANCELLED`). An unconfirmed cancel opens `ENTRY_REMAINDER_NOT_CANCELLED`, which
  blocks new exposure in the instrument. Further entry fills resize protection to the full position
  before it can be `CONFIRMED`; a resize that cannot be confirmed leaves `UNPROTECTED_POSITION`.
* **An entry's fill is never inferred from a child.** At IBKR a bracket child is PreSubmitted before
  its parent fills and may stay PreSubmitted afterwards (stops held broker-side). An entry's state is
  decided only from its own row in open or completed orders and its own executions. When those are
  missing or incomplete the intent is `UNRESOLVED` with an `ENTRY_STATE_UNKNOWN` exception and new
  exposure in the instrument is blocked; it is never adopted FILLED or CANCELLED on inference. An
  order that leaves the working set takes its final state from its completed-orders row.
* **Protective time in force.** `ExecutionConfig.protective_tif` (default `GTC`) sets the TIF of
  stop and target children. With `DAY` the stop expires at the session end and reconciliation then
  reports the open position `POSITION_WITHOUT_PROTECTIVE_STOP` until a human acts.
* **Follow-ups.**
  * ADD is a plain limit entry. Its fill is covered by resizing the existing children.
  * REDUCE and CLOSE are marketable limits: the bid (sell) or ask (buy) of a usable broker quote,
    moved by `max_price_deviation_pct` and snapped to the contract tick inside the collar (exits
    are unchanged by the entry-side correction of 12 November 2026). With no usable quote nothing is
    sent and `EXIT_WITHOUT_QUOTE` opens; the broker-side stop stays the protection. They are
    refused if they exceed the ledger or the broker position. Before one is sent, it is netted
    (next section). Two options, off by default and used by the paper experiment's stage 3
    (docs/IBKR_PAPER_ORDERS.md, "Stage 3: the close"): `exit_price_policy="TOUCH"` prices the
    exit at the touch itself (a sell at the bid snapped up, a buy at the ask snapped down), and
    `exit_validity_seconds` bounds its life: `sync` cancels an exit still working after that long,
    confirms the cancel and ends it `EXIT_UNFILLED_CANCELLED`, and in touch mode the limit is
    priced again after the netting (no usable quote: not sent, `EXIT_WITHOUT_QUOTE` /
    `AFTER_NETTING`). TOUCH requires `exit_validity_seconds` (refused at construction otherwise).
    An unconfirmed cancel opens `EXIT_CANCEL_UNCONFIRMED` and places nothing, and in that mode an
    exit of unknown outcome is never resent (`EXIT_OUTCOME_UNKNOWN`).
  * **The stop after an exit that ended unfilled (both exit modes).** When the netting cancels
    the idea's stop (or target, or backstop) because everything held is committed to exits, each
    live exit of the idea is marked (`EXIT_STOP_CANCELLED`). Every `sync` then looks at the marked
    exits that ENDED without a fill report: rejected (the ack, or the completed-orders row), the
    rest cancelled after a part fill (a DAY exit expiring, an exit replaced or cancelled at the
    broker), refused or halted. Each one gets the idea its stop back, once
    (`PROTECTIVE_STOP_REPLACE_SUBMIT`, a new order `<entry>.STP<n>` at the ledger's stop price
    that becomes the idea's stop), only when no attempt of that exit can still be alive, on
    evidence (review round 2): either it was never sent (it ended before any submission), or every
    submission has its own broker evidence (its acknowledgement, a definite submit error, its row
    adopted from the broker's open or completed orders, or an operator settlement). An exit with
    a submission of unknown outcome that only no-trace lookups resolved (resent, then halted,
    refused or rejected, which only a journal written before rule R can hold; or refused at the
    re-price while still unknown) never gets its stop back: that close may still work or have
    filled at the broker, and a stop beside it could reverse the position. One `PROTECTIVE_STOP_NOT_REPLACED` row says so and
    `UNPROTECTED_POSITION` stays open, exactly as before this change. That mark is never cleared
    in practice (review R2-3): an operator settlement takes only an intent of unknown outcome,
    and by the time the mark matters the resend has ended the intent, so `settle` refuses it
    (`INTENT_NOT_UNRESOLVED`). Such a position stays unprotected, and alerted, until the idea is
    flat in the ledger (only the bot's own orders move it: the publisher's next close); a stop or
    an exit placed by hand at the broker is not the bot's order and is not recognised, so the
    alert stays open beside it (OPERATIONS.md says what the operator can do). Further conditions, from
    broker reads made then: no exit of the idea is recorded, of unknown outcome or working (in the
    default mode an exit of unknown outcome stays unresolved until it is adopted, settled or
    released: under rule R it is never sent again, so it counts as live throughout); the old
    stop is gone from the working orders and cancelled in the completed orders; and the broker reports no exit fill the ledger has not applied
    (`EXIT_FILLS_NOT_APPLIED`). Never after an exit reported FILLED. Its size is the smallest of
    the ledger after every applied fill, the broker position less every working exit-side order
    in the contract (one-cancels-other siblings once) and what was held before the exit less its
    reported fill; nothing when that is zero. It is written ahead and never resent: a lost
    acknowledgement is adopted by its ref if it appears, a rejection or a definite failure is not
    retried, and `UNPROTECTED_POSITION` stays open (evidence only: a confirmed stop or a flat
    idea). A read that fails at that moment defers it to the next sync
    (`PROTECTIVE_STOP_REPLACE_DEFERRED`). The halt does not stop it (protective orders are sized
    under the halt; a reduce-only stop capped at what is held adds no exposure). The journal
    markers make it survive a restart. In the default mode, if an exit whose stop was placed
    again is later seen working at the broker under its own ref (a contradiction of the evidence
    it ended on), it is live again: the intent becomes WORKING, counts as committed, the stop is
    sized beside it (cancelled when everything held is committed) and `EXIT_SEEN_AFTER_ITS_END`
    opens. It is never revived once it has filled or its idea is flat: it is cancelled instead
    (a surplus exit order, under "The never-resend rule"), and if it later vanishes from every
    report it is never sent again (cancel before a resend, same section). **When such a revived
    exit is shown ended again (review R2-1, S1).** Passive reads
    never bring the stop back beside it: a broker that omits a live order from its open orders
    while still listing its old rejection gives exactly the reads a stale broker gives. So:
    1. *Watching.* A successful sync read shows the revived exit ended when its ref is absent
       from the open orders and its intent has left WORKING to CANCELLED or REJECTED on its own
       completed-orders row. Such reads are counted by time, never by sync calls: a read counts
       only `settle_seconds / (exit_no_trace_lookups - 1)` seconds (at least 1 s) after the
       previous counted one, so several syncs inside one `execute()` are one read, and
       `exit_no_trace_lookups` counted reads span at least `settle_seconds` (defaults: 3 reads,
       one per 5 s, 10 s). A read that shows it working (or of unknown outcome, refused or
       halted) and a restart start the count again (it is kept in memory, like the position
       runs). A failed sync neither counts nor restarts it (review C3): failed reads in between
       only delay the stop, by the cycles they take. One wrong read does nothing. What still
       holds the stop off: a restart before every counted read (each new process counts from
       one), and a broker that shows the exit working again before the third counted read.
       Meanwhile the operator sees `UNPROTECTED_POSITION` (alerted, blocking new exposure in
       the instrument) and `EXIT_SEEN_AFTER_ITS_END`, whose text says the bot cancels the exit
       after 3 reads over 10 s; protect or exit by hand if that does not happen.
    2. *The proof.* After the last counted read the bot cancels that exit and confirms the
       cancel (`EXIT_REVIVED_CANCEL_REQUESTED`, then the usual cancel confirmation: the cancel
       applied or the order not found, then the ref gone from the working orders and listed in
       the completed orders). In a stale world the cancel changes nothing; in a world where the
       broker hides a live order it really ends it, so no stop is placed beside a live exit.
       The sync then reads the broker again, so a fill that beat the cancel is applied first.
    3. *Confirmed.* The intent takes the broker's final state (FILLED if the cancel lost the
       race, CANCELLED after a part fill) and the public reason `EXIT_CANCELLED_TO_CONFIRM_END`;
       a record of that name (acknowledge class, blocking nothing, resolved when acknowledged or
       when the idea is flat) tells the operator that the bot cancelled the exit to make sure of
       it and whether it executed. The record is raised only while the idea still holds a
       position and the exit did not fill (review C2); the journal row is always written. `EXIT_ENDED_AGAIN` is journaled (evidence "cancel confirmed")
       and the `EXIT_SEEN_AFTER_ITS_END` record resolved. The stop the revival cancelled may then
       come back, sized and checked exactly as above (never after FILLED; after a part fill, for
       what is still held; the evidence rule included). A later publisher close or stop change
       goes through the normal path.
    4. *Not confirmed* (the request refused, its acknowledgement lost, the order still listed,
       the broker unreadable): `EXIT_CANCEL_UNCONFIRMED` opens once (same kind as the bounded
       mode's, its own text), nothing is placed for the idea while it is open, and the cancel is
       asked again only after a new full count of reads, at most
       `REVIVED_EXIT_CANCEL_ATTEMPTS` = 3 times per exit (the count is journaled, so it survives
       a restart). A later confirmed cancel resolves it (`EXIT_CANCEL_SETTLED`), as do the
       order's own fill and the idea being flat while the order is not listed working (review
       C1). After the third unconfirmed attempt nothing more is asked; the record stays open
       until one of those, and its operator action says what to check.
    An exit whose own fill ends it (its executions, or its row reports it filled) is recorded at
    once (evidence "filled"); nothing follows it. That holds whatever state an earlier completed
    row left the intent in: once its applied executions cover its quantity it becomes FILLED
    (`INTENT_FILLED`), and no cancel is sent for it (review C2). `EXIT_ENDED_AGAIN` is written only for these
    two kinds of end, never for a refusal or a halt (review N1). **Residual:** a stop can still
    sit beside a live exit only if the broker, for an order that is in fact working, both omits it
    from its open orders and lists a terminal completed row for it on reads spread over
    `settle_seconds`, and then answers the bot's cancel as not found (or accepts it without
    applying it) while still omitting it. **Bound:** the stop comes back after at most
    `STOP_RESTORES_AFTER_REVIVAL` = 2 such confirmed ends per exit (at most three times in all,
    the first one included). At the third confirmed end nothing more is placed for that exit: one
    `PROTECTIVE_STOP_NOT_REPLACED` row, and `EXIT_SEEN_AFTER_ITS_END` opens once more with a text
    that stays true whatever the broker shows later ("shown working after it had ended, and then
    ended again, 3 times ... not placed again any more ... if UNPROTECTED_POSITION is open for
    this idea, no stop works for it"), resolved only when the idea is flat. From then on the exit
    still counts as working whenever the broker shows it working (no stop beside it), but its
    flips journal and raise nothing new; only the intent's own state change row
    (`INTENT_REJECTED`) is written, as before this change. The marks for all this
    (`EXIT_SEEN_AFTER_ITS_END`, `EXIT_REVIVED_CANCEL_REQUESTED`, `EXIT_ENDED_AGAIN`) are journal
    rows; only the count of reads is in memory. The
    bounded mode never revives an exit and is unchanged. Only a plain execution-series stop is placed again: a
    reference-series stop or a backstop (multi-asset) is left to a human
    (`PROTECTIVE_STOP_NOT_REPLACED`, `UNPROTECTED_POSITION` open), because placed apart, outside
    their bracket, two protective orders could sell twice what is held. For the same reason a
    target is never placed again: in the default mode the stop comes back alone and
    `PROTECTIVE_TARGET_NOT_REPLACED` (a record, blocking nothing, resolved when the idea is flat)
    says so; a later target change, or a change of stop and target together, then fails as a
    whole (`MODIFY_NOT_CONFIRMED`). The bounded mode keeps its earlier rule and leaves an idea with
    a target to a human. A REDUCE that leaves part of the position uncommitted only resizes the
    children (it cancels nothing), so a reduction that ends unfilled has its stop and target
    sized back up by the ordinary upkeep, in both modes. Each sync reads only the journal rows
    added since the last one (by seq) and looks only at ideas that still hold a position (and, for
    an end after a revival, only at the exits revived and not yet ended again), so its cost does
    not grow with the history. Positions left without a stop by a build before this
    change carry no marker and are not healed by it: they need a human or the publisher's next
    close. Visible differences from before: in the runtime's action rows a rejected close whose
    stop came back reads `REJECTED` (protection confirmed) where it read `EXCEPTION`, and an
    ended exit on a reference-series or backstop idea adds one `PROTECTIVE_STOP_NOT_REPLACED`
    journal row (its orders, ledger and exceptions are unchanged).
  * MODIFY amends the working stop or target to an absolute price, then confirms the new price at
    the broker.

## Instruments

One execution core serves stocks, ETFs, futures and options; asset-specific behaviour belongs in
policies, not in separate engines. An instrument is identified by `ContractRef.contract_key`
(security type, symbol, expiry or contract month, strike, right and broker contract id), never by
symbol alone: two months of one future are two instruments, and a stock and a future sharing a
symbol never net. Intents, ledger positions and order rows persist the contract and its key;
positions, caps, netting, exit checks, reconciliation and the journal use it.

`ContractRef` carries optional fields whose defaults describe a stock, so a stock behaves exactly
as before: `multiplier` 1, `min_tick` 0.01, `size_increment` 1, `expiry` / `strike` / `right` /
`local_symbol` None. Notional and exposure are quantity x price x multiplier. Before an order is
built, stop and target prices must be multiples of `min_tick` (`STOP_PRICE_OFF_TICK`,
`TARGET_PRICE_OFF_TICK`) and quantities multiples of `size_increment` (`QUANTITY_OFF_INCREMENT`).
Those are refused, never rounded, so a protective stop is never loosened. Entry and exit limits
are snapped, a buy limit down and a sell limit up (an entry never past its stated price, an exit
always inside the collar). Sessions, rollover,
margin and option chains are not implemented beyond what the multi-asset mapping states.
`BrokerPosition.avg_cost` is per unit, before the multiplier. A future, option, CFD or spot
commodity reaches the coordinator only through an approved version-2 mapping entry. The gateway
then approves with an `ExecutionPlan`, and the coordinator follows it: units per signal, the entry
level in execution prices, and stop and target in their own series. A REFERENCE_TRIGGER plan
produces conditional exits (`OrderIntent.condition`) and an optional backstop (role `BACKSTOP`,
ref `<entry>.BKS`). A follow-up executes only in its idea's own contract. See
`docs/MULTI_ASSET_MAPPING.md`.

## Risk gates

Every entry and add passes the nine independent risk gates of `tradingbot.risk`
(`docs/RISK_GATES.md`) at the last check before it is sent (`_entry_checks`, also on a resend),
with the limit actually sent, the stop held in the execution series, the resolved contract's
multiplier, the ledger and broker positions, working entries, the broker's account values
(`AccountValues.account_values()`, additive; the simulated broker computes its own account from
its fills, positions, quotes and the owner's margin figures; the shadow broker returns the
simulation's) and the broker's environment declaration. All nine always run; a refusal lists
`RISK_GATES_FAILED` and every failing gate's codes, added to any cap refusal of the same check.
Each evaluation is journalled as `RISK_GATES` (numbers and codes only, including economic
leverage, borrowing and performance margin). Exits, reductions and protective amendments never
pass through the risk gates. With no `[risk]` table the cash baseline applies: the portfolio is
not built and no extra quote or position is read, so the call trace is unchanged.

## Exit netting

The broker's reduce-only flag is never relied on. Before a REDUCE or CLOSE is sent:

1. Every working entry or add order of the idea is cancelled. The cancel is confirmed: the order
   has left `open_orders()` and appears terminal in `completed_orders()`. Otherwise a later fill
   could reopen the position unprotected.
2. A CLOSE also cancels, and confirms, every earlier resting REDUCE / CLOSE of the idea.
3. `sync()` applies anything that filled meanwhile. If the position changed, nothing is sent.
4. The protective children are resized to `position − other working exits − this exit`, or
   cancelled when that is zero. Each change is confirmed at the broker.
5. `sync()` runs again. A cancel or resize that lost the race with a fill changes the position, and
   then nothing is sent.
6. Account check, from broker truth: every working order on the exit side of the instrument
   (one-cancels-other siblings count once, at the larger remaining), plus exits of unknown
   outcome, plus this exit, must fit inside the broker position.

Any step that cannot be confirmed within `ExecutionConfig.confirm_attempts` broker reads ends the
intent `REFUSED` with `EXIT_NOT_NETTED` and an open exception. Nothing is sent, and the children
are sized back to the position. The same netting runs before a recovered exit that was never
sent (`attempts` 0) is sent, and before rule R's one replacement is sent. The working exit
quantity therefore never exceeds the position.

## Halt

While the halt file exists:

* Every `sync()` cancels every working entry and add order (risk-reducing) and immediately applies
  any fill that beat the cancel.
* Protective orders are still resized and cancelled to match the position. Sizing protection never
  adds exposure.
* Nothing that could create or increase exposure is submitted or amended: OPEN, ADD and recovery
  resends end `HALTED`.
* As before, REDUCE, CLOSE and MODIFY also end `HALTED`.

## Intent state machine

```
           record (write-ahead, one transaction with its order rows)
                 |
             RECORDED --halt file--> HALTED
                 | submit
     ack lost /  |  ack
     error       v
 UNRESOLVED <--+ WORKING --fills--> FILLED
     |         |    \--broker--> CANCELLED (may carry a partial fill) | REJECTED
     | lookup by order_ref (open_orders + executions + completed_orders)
     +-- found ------------------> adopt broker state (WORKING / FILLED / REJECTED / CANCELLED);
     |                             an exit whose own executions show part of it with no row
     |                             stays UNRESOLVED (case D: journaled once, not per cycle)
     +-- not yet settled --------> stays UNRESOLVED, looked up again later
     +-- older than horizon -----> stays UNRESOLVED + open UNKNOWN_OUTCOME_BEYOND_LOOKUP_HORIZON
     +-- submitted entry/add, ---> stays UNRESOLVED, looked up every cycle; after the settle
     |   no trace                  + open UNKNOWN_OUTCOME_ENTRY_NOT_RESENT, instrument blocked
     +-- submitted exit, no -----> default mode, rule R: NEVER sent again under its ref. The
     |   trace in N lookups        cancel is asked (at most 3 times, each after a new run of
     |   over the settle           lookups) and the broker read again: it shows the order: adopt;
     |                             anything else ("not found" included): stays UNRESOLVED + open
     |                             UNKNOWN_OUTCOME_EXIT_NOT_RESENT, counted as committed for its
     |                             last known unfilled quantity. Bounded mode: never resent,
     |                             EXIT_OUTCOME_UNKNOWN (unchanged)
     +-- never submitted --------> sent once (an exit re-priced first if older than
     |   (attempts 0)              max_exit_intent_age_seconds; an entry/add only if it passes
     |                             the entry checks again now, else REFUSED + open
     |                             STALE_AFTER_UNKNOWN_OUTCOME)
     +-- entry's own row/fills --> stays UNRESOLVED + open ENTRY_STATE_UNKNOWN
         missing or incomplete
 definite submit error ---------> REJECTED (SUBMIT_ERROR), never resent
     +-- lookup failed ----------> stays UNRESOLVED (reconcile: INTENT_STUCK_UNRESOLVED)
 REFUSED: precondition failed before anything was recorded for the broker, or a stale entry/add,
          or an exit that could not be netted (EXIT_NOT_NETTED) or priced (EXIT_WITHOUT_QUOTE)
 APPLIED: a MODIFY whose new prices were seen at the broker
 RECORDED --halt file--> HALTED, for every action
 RECORDED exit --netting not confirmed--> REFUSED (EXIT_NOT_NETTED), nothing sent
 WORKING --left open orders, no completed row, not fully filled--> UNRESOLVED + ENTRY_STATE_UNKNOWN
                                                  (an exit: EXIT_STATE_UNKNOWN, then rule R)

 Default mode, rule R, an exit held back (UNRESOLVED after a submission) that then ENDS:
   CANCELLED / REJECTED, unfilled > 0, end proven by the broker (a terminal row for every order
   sent under its ref, none listed working)
     +-- superseded / taken over by the operator / idea flat / itself a replacement
     |       --> EXIT_REPLACEMENT_NOT_SENT (why), its stop placed or sized for what is held
     +-- position confirmed over the window, no foreign exit-side order, nothing could exceed
     |   what is held --> EXIT_REPLACEMENT_RECORDED + the replacement intent (RECORDED, ref
     |       <ref>.R1), one transaction, then the normal netting and account check and submit;
     |       the replacement is itself under rule R and earns no further replacement
     +-- any other proof missing --> waits (EXIT_FOUND_BEFORE_RESEND says what is missing)

 Default mode, the operator takes an exit over (each applied in its own call; settlement.py):
 UNRESOLVED exit (held back) --settle_intent NOT_AT_BROKER / CANCELLED--> CANCELLED (settled):
     still counted as committed until the broker proves its end (SETTLED_EXIT_END_PROVEN) or
     a release takes effect; a never-submitted exit (attempts 0) stops counting at once
 UNRESOLVED exit (held back) or settled exit --release_exit_absent (RELEASE <ref>
     ABSENT_AT_BROKER_ALL_CLIENTS)--> settled NOT_AT_BROKER + OPERATOR_RELEASE_ATTESTED;
     a normal sync, once the position is confirmed over the window from the attestation and
     every exit-side order is the bot's --> ATTESTED_EXIT_RELEASED: it no longer counts; only
     the bot's own stop follows (never a replacement, never another order); anything under the
     ref seen at the broker since --> ATTESTATION_VOID, it counts again
 idea --attribute_executions (ATTRIBUTE <idea> <exec_id>=<quantity>,...)--> the ledger moves by
     the broker's own executions; protection reconciled by the next sync
 Any APPLIED settlement, release or attribution since the exit was recorded takes it over for
 good: no replacement (EXIT_REPLACEMENT_NOT_SENT OPERATOR_SATISFIED when the operator completed
 it, else OPERATOR_TOOK_OVER), also when the broker's terminal row comes later; a replacement
 recorded and not yet submitted --> REFUSED, never submitted. A REFUSED request or an
 acknowledgement takes nothing over.
```

A RECORDED, UNRESOLVED or WORKING exit counts against the idea's cover (see Protection). A
`RECOVERY_LOOKUP` row is journaled when an intent's state or attempt count changes, not on every
cycle.

A restart leaves an intent in `RECORDED`, because nobody can tell whether the request left the
process. `recover()` treats it exactly like `UNRESOLVED`: with `attempts` 0 (the process died
before counting the attempt) it is sent once; with `attempts` 1 or more (counted, maybe sent) an
exit falls under rule R and is never sent again under its ref.

## The never-resend rule

An order whose outcome is unknown is never sent again on assumption. The coordinator first looks the
order up at the broker by `order_ref` in `open_orders()`, `executions()` and `completed_orders()`
(IBKR `reqCompletedOrders`):

* If it finds the order, it adopts it (`ADOPTED_FROM_BROKER`). An order the broker rejected or
  cancelled is visible only in completed orders; it is adopted as `REJECTED` / `CANCELLED` and not
  resent.
* **A submitted entry or add of unknown outcome is never resent automatically (review F5).**
  Duplicate prevention must not depend on a fixed wait being longer than the broker's visibility
  lag. The intent stays `UNRESOLVED`, is looked up on every cycle and adopted if it appears. Once
  `settle_seconds` have passed it opens `UNKNOWN_OUTCOME_ENTRY_NOT_RESENT` for a human, and new
  exposure in the instrument is refused (`UNRESOLVED_ENTRY_IN_INSTRUMENT`) while it is unresolved.
  If it appears later it is adopted and the exception is resolved (`UNKNOWN_OUTCOME_SETTLED`).
* **An exit: rule R (the owner's DECIDED 61, decision 1; default exit mode only).** After a
  submission whose acknowledgement was lost, no second order is EVER sent under the same ref.
  No-trace lookups, however many, an elapsed settle period, an unchanged position and a cancel
  answered "not found" are each no proof that the order ended: a broker that hides a live order
  from open orders, executions and completed orders, and denies it to a cancel, gives exactly
  the reads of an order that never arrived, and the position shows a hidden fill only after it
  has happened. So, after `settle_seconds` and `exit_no_trace_lookups` (minimum 3) consecutive
  no-trace lookups spread over it (`NO_TRACE_LOOKUP`, a failed lookup restarts the count), the
  bot asks the broker to cancel the order under that ref (`RESEND_CANCEL_REQUESTED`, journaled
  before the request) and reads open orders, executions and completed orders again, up to
  `confirm_attempts` times (`RESEND_CANCEL_RESULT`):
  1. *The broker shows the order now* (the cancel reached a hidden original, or a late fill or
     row appeared): `FOUND`, adopted exactly like any order found by its ref. If it ended
     unfilled or part filled, its late replacement is decided below (under a new ref).
  2. *The broker answers "not found" and still shows nothing*: `NOT_FOUND`. Held back exactly like
     an unconfirmed cancel (before rule R this sent the close again under the same ref; that
     resend is what all 20 reversals of the owner's proof P1 needed).
  3. *Anything else* (the request failed, its acknowledgement was lost, it was accepted but the
     broker still shows nothing, or the broker could not be read): `UNCONFIRMED`, held back.

  The cancel is asked again only after a new run of `exit_no_trace_lookups` no-trace lookups
  over `settle_seconds` (the request row restarts the run, also across a restart), at most
  `RESEND_CANCEL_ATTEMPTS` = 3 requests per exit counted from the journal, so a process that dies
  between a request and its result does not earn a fourth; then `EXIT_NOT_RESENT` is journaled
  once and the intent is only looked up from then on, with nothing more journaled per cycle. An
  exit seen working after its end (`EXIT_SEEN_AFTER_ITS_END`, the revival of review #96) is held
  back for good on its first "not found". The cancel is what turns a hidden live original into a
  visible ended one; it needs the adapter to reach an order of the bot's under its ref (the same
  client id, or a stored broker order id), which only a paper session can show.

  **What counts as committed.** The held-back exit's last known unfilled quantity counts as
  committed (the store's `committed_exit_quantity`: no stop is sized beside it, a later exit that
  with it could exceed what the idea holds is refused) until one of: the broker lists it working
  (adopted, the idea's working exit); its own fills cover it (FILLED); or every order sent under
  its ref has a terminal row in the completed orders (counted by broker order id) and none is
  listed working. Under rule R an exit is sent at most once under its ref, so its one terminal
  row is that proof. An exit never submitted (`attempts` 0: the process died between the
  write-ahead record and counting the attempt) is still sent once, re-priced first if older than
  `max_exit_intent_age_seconds`.

  **What the operator sees.** `UNKNOWN_OUTCOME_EXIT_NOT_RESENT` opens once, at the first held-back
  decision (SETTLE class; it blocks new exposure in the instrument; it resolves when the broker
  shows the order, on the release, or on a settlement; "not found" no longer resolves it).
  Its text names what is held, what the unresolved order may still sell (its last known unfilled
  quantity, capped at what is held), that a sale by hand while it may work can leave the account
  short by up to that much, the action (find it at the broker for every client and cancel it;
  once the broker shows it ended the bot places its stop and sends the exit once under a new
  ref), the release by its phrase (`RELEASE <ref> ABSENT_AT_BROKER_ALL_CLIENTS`) and how to
  attribute a hand sale (`ATTRIBUTE <idea> <execution id>=<quantity>`); the text follows the
  order's state (one `UNKNOWN_EXIT_TEXT_CHANGED` row per change). When the idea is flat while the
  order may still execute, the record stays open (blocking) and leads with that separate risk:
  "the idea is flat; the order <ref> for <n> may still execute; if it does the account is short
  by up to <n>; check it at the broker for every client, cancel it if found, then RELEASE ...".
  The shares without a working stop have their own alert (below). Case D (the exit's own
  executions shown, its order row not) opens this record only once the idea is flat (an
  attribution that flattens the idea opens it at once); its text says that the release does not
  apply to it (the broker shows its executions, so it reached the broker; the release is refused)
  and that the order's own row, which a cancel at the broker brings, resolves it.

  **The late replacement (DECIDED 61, decision 2; DECIDED 62, points 1 and 2).** When a held-back
  exit (its cancel asked, nothing sent since; not a revived one) has ended unfilled or part
  filled (cancelled or rejected), every normal sync decides, from its own reads:
  1. *Does the publisher's exit still apply?* Not if the ended order is itself a replacement
     (`ALREADY_REPLACED`: the original plus at most one replacement, never a third order), a
     later publisher exit of the idea was submitted since (`SUPERSEDED`: an order went to the
     broker under its ref, its attempt counted, whatever happened to it afterwards; that exit
     decides), the
     operator took the exit over since it was recorded (an applied settlement of it or of its
     replacement, an applied release `OPERATOR_RELEASE_ATTESTED`, or an applied
     `OPERATOR_EXECUTION_ATTRIBUTED` for its idea; rows with status REFUSED and acknowledgements
     do not count): `OPERATOR_SATISFIED` when the operator completed it (a FILLED settlement,
     attributed executions covering its unfilled quantity, or the idea flat after an
     attribution), else `OPERATOR_TOOK_OVER`, for good, even when terminal evidence arrives
     later; or the idea is flat (`IDEA_FLAT`). Then `EXIT_REPLACEMENT_NOT_SENT` (a record to
     acknowledge, and its row, once) says why, and the stop is placed or sized for what is held
     like after any exit that ended.
     The owner's DECIDED 66: a later publisher exit that was refused (typically refused beside
     this held-back exit, decision 5 below), halted, or never sent does NOT supersede it: the
     held-back exit keeps its one replacement under every check here and below. While a later
     exit is recorded and not yet sent (inside its own netting, or across a crash until the
     next cycle's lookup sends or refuses it) the question waits quietly: sent, it supersedes;
     ended unsent, it does not. The refused
     exit stays refused and is never sent later (a duplicate delivery of it sends nothing); its
     own records say it was not sent (`EXIT_NOT_NETTED`, to acknowledge) and, while shares had no
     stop, `EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT`, which resolves on its usual evidence (the
     stop covering every share once the held-back exit no longer counts, or the idea flat once
     the replacement has filled). Neither path makes a third order for the held-back exit: its
     own ref, and at most one order under its replacement ref. The replacement carries out the
     held-back exit only: after a held-back REDUCE and a CLOSE refused beside it, the reduce's
     replacement sells its part and the bot keeps the rest with its stop for it, while the
     publisher is flat; the refused close is told then only by its `EXIT_NOT_NETTED`.
  2. *Is its end proven by the broker?* No order under its ref listed working, and a terminal row
     for every order sent under it, counted by broker order id.
  3. *Is it safe?* The broker's position in the contract equals the ledger's and is corroborated
     over the reconciliation window (the same value on `exit_no_trace_lookups` spaced reads over
     `settle_seconds`); no order that is not the bot's works on the exit side of the contract;
     and no other exit of the idea could, with the replacement, exceed what the idea holds.

  When all hold, `recover()` sends it right after that sync: ONE replacement per publisher exit,
  under the deterministic ref `replacement_ref(<ref>)` = `<ref>.R1`, for at most the smaller of
  the original's unfilled quantity (the larger of the ledger's fills and the broker row's) and
  what this idea still holds, priced from a fresh quote. The new intent, its order row,
  `INTENT_RECORDED` and `EXIT_REPLACEMENT_RECORDED` are written in ONE transaction before
  anything is submitted; then the normal netting, re-pricing and account check run, and any of
  them may refuse it (`EXIT_REPLACEMENT_NOT_SENT` then carries the refusing check's code; no
  usable quote: recorded refused, `EXIT_WITHOUT_QUOTE`). A crash at any point between the proof
  and the acknowledgement sends it at most once: inside the transaction nothing is recorded (the
  next sync decides again); recorded but not counted (`attempts` 0), the next `recover()` checks
  again that the exit still applies (an operator who took it over in between ends it REFUSED,
  never submitted, with `EXIT_REPLACEMENT_NOT_SENT`) and sends it once; counted, it is under
  rule R like any exit, never sent again under its ref, and its own end earns no further
  replacement (`ALREADY_REPLACED`). A ref that exists is never recorded again, so neither a
  restart, nor a duplicate delivery of the post (the original's intent answers it), nor a replay
  of the journal (the marks are rebuilt from it) can make a third order. While the halt file
  exists the replacement waits. A genuinely NEW publisher instruction is not bound by this cap:
  it is netted and checked after every unresolved order of the idea is counted (decision 5
  below), and if it is sent it is a new original with its own ref and its own single
  replacement. While steps 2 or 3 are missing for a reason other than the window still filling,
  `EXIT_FOUND_BEFORE_RESEND` (to acknowledge; resolved when the replacement is sent or decided
  against, or the idea is flat) says what is missing (its text follows it, one
  `EXIT_REPLACEMENT_WAITING` row per change); the stop works for what is held meanwhile.

  **The stop that comes back (the reviewer's REDUCE prediction).** After a hidden fill of a
  held-back REDUCE the broker holds less than the ledger while the reduce still counts as
  committed; once the window confirms that lower position, the cover rule (review N1) cuts the
  stop on the remaining share ("the broker holds nothing this order may cover"): the bot cannot
  tell "my hidden reduce filled" from "my reduce still works and another seller sold", and in the
  second case a stop beside the live reduce could sell what is not held. Between that cut and the
  evidence NOTHING of the bot's protects that share; the operator has been alerted since the
  first cycle (below). The same holds for the later of two ideas in one contract (the cover rule
  shares the broker's position in idea order). Such a cut stop is owed back
  (`_return_cut_stops`, `PROTECTIVE_STOP_RETURN_SUBMIT`, once, never resent) in the first sync
  whose reads show: no exit of the idea may still work, the broker's position in the contract
  equals the ledger's and is corroborated over the window, every exit-side order is the bot's,
  no exit's fill is reported beyond what the ledger applied, and the old stop cancelled at the
  broker; for the smaller of what the idea holds and what the broker holds less every exit-side
  order listed and every other idea's exit that may still sell without being listed. That is the
  sync in which the fill is reported (or the terminal row with its executions; a row alone
  waits for the executions), or the one after an operator's release or attribution makes the
  ledger agree (the release: the exit is settled, then `ATTESTED_EXIT_RELEASED` is journaled
  under its ref once it takes effect, which also clears its pending attempt so that
  `_restore_stop` gives a CLOSE's cancelled stop back). In a contract two ideas share, a hand
  sale attributed to one idea gives the other idea's stop back at exactly what it holds (the
  owner's case: A holds 2 and B 3, a hand sale of 2 attributed to A gives A flat with no stop and
  B's stop at 3; a sale of 1 gives A's stop 1 and B's 3). Its target, cut with it, is not placed
  again (`PROTECTIVE_TARGET_NOT_REPLACED`).

  **Journal once per material change (DECIDED 61, decision 6).** Case D of proof P2 (the exit's
  own execution shown, its order row not): `ADOPTED_FROM_BROKER` and `EXIT_STATE_UNKNOWN` once,
  then, while the executions are the same and no row shows, nothing is journaled, adopted or
  synced again for it (the cycle's three lookup reads and its own sync still run: a new
  execution, the order's row appearing, a position change and the lookup horizon are checked
  every cycle). The frozen settlement: `SETTLEMENT_NO_TRACE_LOOKUP` is journaled until the run the
  evidence rule needs is complete, then not while the result does not change;
  `SETTLEMENT_LOOKUP_FAILED` once per failure streak (default mode; the bounded mode keeps one row
  per lookup). The bot does not ask the broker to cancel case D's hidden remainder (it has a
  trace, so the no-trace run never starts): the alert names it and the operator cancels it.

  **The one alert for shares without a working stop (DECIDED 62, point 3).** At the end of every
  completed reconciliation cycle (`recover()`), for every idea holding shares, either the bot's
  own working stop covers the whole held quantity and no record of the class is open, or exactly
  one is: the class `WITHOUT_STOP_KINDS` is `HELD_WITHOUT_WORKING_STOP` alone (EVIDENCE class,
  blocking nothing). Only the cycle's last step (`_alert_without_stop`) opens, updates or
  resolves it, from one computation (what the bot's own working stop covered at the cycle's last
  protection check, `_stop_cover`), so what happens inside a cycle (a stop placed and cancelled
  again in one sync, as when an original's end and its replacement are decided together; the
  protection check switching to `UNPROTECTED_POSITION` at a hidden fill) never makes a second
  record: one stretch without a stop is one record. A sync outside the cycle (an `execute()`,
  an operator's call, `lift_verified_blocks`) leaves it as the last cycle left it.
  `UNPROTECTED_POSITION` is not of the class: the protection check raises and resolves it
  exactly as before rule R (a stop not confirmed, a price or backstop mismatch, a broker position
  that differs from the ledger: blocking, its own text, no count of shares without a stop), and
  it may be open beside the alert, or alone when the bot's stop covers every share held. A
  resting exit commits shares but is no stop cover: an ordinary acknowledged close still resting
  when the next cycle runs opens it; an exit that fills before then never does. Its text leads
  with "<n> of <held> <SYM> held by <idea> WITHOUT a working stop (the bot's stop covers <s>)",
  then what may still be sold (bought) by the resting or unresolved exits with their refs and
  states (the idea's own, and in a contract ideas share every other idea's exit on the same side
  that is resting, recorded, of unknown outcome or ended but not proven ended, named with its
  idea: it sells from the same position at the broker), what a hand sale beside them risks, the
  release by its phrase where it applies (the idea's own exits), and how to attribute a hand sale.
  In a contract ideas share, or whenever fewer shares could be sold by hand than are without a
  stop, it also says how many the broker holds in the contract (the cycle's last read), how many of
  them the bot's working orders of every idea there may still sell (every idea's stops, targets
  and backstops, a bracket's stop and target once, and the exits named), and so how many could be
  sold by hand without an order of the bot's selling them too (acceptance N-1: in the owner's
  A 2 / B 3 case after an unattributed hand sale of 2, A's stop 2 and B's resized stop 1 already
  cover the 3 the broker holds, so 0). "No order of the bot's may still sell them" appears only
  when no exit is named and that number covers every share without a stop. When the broker holds
  less than the ledger of the contract's ideas, it says so and points to the attribution ("if you
  sold by hand, attribute that sale by its execution id to the idea it was for"), not to another
  sale. It opens on
  the first cycle that finds the state, follows the quantities (one `WITHOUT_STOP_TEXT_CHANGED`
  row per change, no new record), survives restarts (one record, so the runtime's alert
  `EXC:<record id>` notifies once) and resolves at the end of the first cycle whose protection
  check finds the stop covering what is held, or the idea flat. The bounded mode raises no such
  record. One live number: the count of
  shares WITHOUT a working stop is stated only from this computation. The refused exit's record
  (`EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT`, below) keeps the owner's lead with that count and
  follows it (one `WITHOUT_STOP_TEXT_CHANGED` row per change); the order's own records
  (`UNKNOWN_OUTCOME_EXIT_NOT_RESENT`, `STOP_WITHHELD_AFTER_SETTLEMENT`) state what the order may
  still sell and what is held, never a count of their own of shares without a stop. A record
  names the release by its phrase only where the release applies.

  **The stop after a manual settlement (the owner's decision, round 2; for every exit since
  round 3, review B2).** A settlement alone never restores protection. An exit the operator
  settled `NOT_AT_BROKER` or `CANCELLED` (not contradicted by the broker since) counts as
  committed for its last known unfilled quantity, exactly like a working exit: no stop is sized
  up or placed beside it, whether its netting cancelled the stop (a CLOSE) or only resized it (a
  REDUCE: before round 3 the next sync sized that stop back up to the whole position on the
  declaration alone, and a REDUCE that still worked could then leave the account short). It
  stops counting only when the broker's own orders and fills establish all of this, from the
  reads of one sync (and the reconciliation window behind them):
  1. *The old exit can no longer execute:* no order under its ref is listed working, and the
     completed orders hold a terminal row (filled, cancelled, rejected, inactive) for each of its
     submissions, counted by broker order id. The order's absence from the open orders proves
     nothing.
  2. *The remaining position is confirmed:* the broker's position in the contract equals the
     ledger's, the same value on the reconciliation window's spaced reads (`exit_no_trace_lookups`
     reads over `settle_seconds`, each counted read at least `settle_seconds /
     (exit_no_trace_lookups - 1)` after the previous one). A position that agrees but whose window
     is not complete yet is waited for quietly; one that differs is reported at once.
  3. *Existing protection and manual orders are accounted for:* every working order on the exit
     side of the contract is one of the bot's own. A stop placed by hand, or another client's
     order, is one the bot's upkeep cannot size its own stop around (it sizes to the ledger and
     would grow beside it), so protection stays with the operator.

  A revived exit also needs its end confirmed by the bot's own cancel (review S1). Then
  `SETTLED_EXIT_END_PROVEN` is journaled once and the exit no longer counts: the stop is sized,
  or placed again for an exit whose netting cancelled it, for the uncovered quantity only, and
  nothing is placed if the idea is flat. Until then `STOP_WITHHELD_AFTER_SETTLEMENT` (EVIDENCE,
  blocks new exposure in the instrument, journaled once), the settled order's own record, leads
  with the settled exit and what it may still sell of what is held, says that protection of those
  shares is left to the operator but that they are not safe to sell by hand, names the release by
  its phrase, and says what is missing now (the count of shares without a working stop is the
  idea's one alert's, above): its text follows the missing condition (rewritten, with one
  `STOP_WITHHELD_REASON` row, only when that condition or the holding changes; round 3, N-e). It
  resolves when the proof is in and the bot's stop covers every share, or when the idea is flat.
  While the operator's own stop or order works on the exit side the proof never comes: the bot
  never sizes its own stop beside it and the record, with the instrument's block, stays until the
  idea is flat (the owner's "leave protection to the operator"; a release does not change that).
  Without a release the proof never comes either, with the same result, for an exit that never
  reached the broker (there is no order whose terminal row could show) or whose terminal row is
  older than the completed orders the bot reads (`lookup_horizon_seconds`, 6 h by default); the
  release (below) stands in for that terminal row. An exit settled before it was ever submitted
  (`attempts` 0, such as rule R's replacement recorded and settled before it was sent) has no
  order that could execute: it stops counting in the first sync after the settlement
  (`SETTLED_EXIT_END_PROVEN`, rule "never submitted"). The proof uses only
  what the sync has read, with per-ref and per-idea lookups (round 3, N-d): a withheld stop costs
  no broker read and no scan of all intents or orders. This rule is the default exit mode's
  only: the bounded mode (the paper experiments) keeps main's rule, and places the stop of a
  settled exit again on the settlement.

  **What rule R removes, and what remains (stated exactly).** Every reversal of the owner's
  proof P1 on `1fd724c` (20 of 216) needed the resend under the same ref after a "not found"
  cancel; rule R makes none, so all 20 go (the rerun on the final commit: 0 of 216). The five
  residuals of review round 2 (S3) each needed such a resend and are removed for every exit
  recorded under rule R: (1) a hidden original already filled with a lagging position read,
  (2) the resend filling before a hidden original's fill is reported, (3) an original delivered
  after the cancel's "not found", (4) a "not found" that is not the broker's answer about that
  order, (5) an excess resend filling inside the reconciliation window. The surplus rule below
  stays as the defence for journals written before rule R, which can hold a resent exit (sent
  twice under one ref; such an exit is adopted from one terminal row as before, guarded by the
  surplus rule and by the no-trace marker that keeps its stop away). What remains possible:
  * A broker that shows a terminal row for the original and fills it anyway (a lying terminal
    row): the replacement, or the stop placed again, can then sell beside it.
  * A hidden original whose fill the broker never reports while the position read lags for the
    whole window: the replacement's proof reads a position that is not true.
  * The operator's own hand sale beside an order that may still work (the texts say what it
    risks and to cancel first), or a wrong release (below).
  * After a position drop the bot cannot explain (a hand sale, an order that is not the bot's),
    its stop stays at the ledger's cover for at least the window (review N1, also on main): a
    stop larger than the position for about 10 s.
  * Shares without any stop of the bot's: the committed quantity of a held-back exit (a CLOSE:
    everything held), a stop cut for want of broker cover until the evidence above, and a close
    that never reached the broker, which the bot no longer carries out at all (held until the
    operator acts: a release, a settlement or a hand exit; the cost of rule R, measured by the
    reviewer's run 7). The alert says so from the first cycle.
  * The one replacement can be refused by a check at that moment (no usable quote, a netting
    cancel the broker does not confirm in time, the account check): the publisher's exit is then
    not carried out, and the record says so. A window that never fills (a restart every cycle, a
    contract whose position changes every cycle) keeps the replacement waiting with no record
    (the stop works meanwhile).
  * Case D's hidden remainder is never asked to be cancelled by the bot, and neither the release
    nor a settlement can end its record while the broker shows its executions: only the order's
    own row does.
  * The adapter facts only a paper session can show: that the bot's cancel reaches its own order
    under its ref, and that the completed orders include every client's rows within the bot's
    horizon (`lookup_horizon_seconds`); a terminal row older than that horizon never proves an
    end.

* **A surplus exit order (default exit mode, review S2 / D1).** Every sync looks at the orders
  listed working under an exit's ref with something left (`remaining > 0`), from the reads the
  sync already makes, counted by broker order id (one order listed twice is one order; review
  round 2, N4). With no exit order listed and no surplus cancel outstanding this costs nothing
  beyond the incremental journal read the exit marks already make; with exit orders listed, one
  read of their intents and one indexed ledger row and fill count per listed exit, so the cost
  follows the exits listed, never the length of the history. Such an order would carry the exit
  out a second time when the idea is flat in the ledger, when the exit has already filled (its
  own fills cover it: another submission under the same ref did it), when a second order is
  listed under that one ref, or when the exit was sent again after no-trace lookups and its
  working remainder exceeds what the broker holds in the contract on its side (the original may
  have filled unreported). Under rule R no exit is sent again under its ref, so the last two
  reasons arise only from journals written before rule R; the rule stays as their defence.

  That last case decides nothing on one read (review round 2, B1; the owner's resend-blocker
  decision). The same lower position must be read on `exit_no_trace_lookups` reads over
  `settle_seconds` (the reconciliation window, the sync's own read included; a read counts only
  when it is at least `settle_seconds / (exit_no_trace_lookups - 1)`, and at least 1 s, after the
  previous counted one, so several reads within one sync on a real clock count once: round 3,
  N-a), and then the bot
  reads the positions again and THEN the open orders (one extra pair of broker reads, only in
  this case) and acts only if they still show the same position and the same shortfall. One
  empty or lagging position read, or a fill landing between the open-orders read and the
  positions read, no longer cancels a legitimate resend (before, that cancel closed half and left
  the rest without a stop). The price is a delay for a resend that is truly beyond what is held:
  measured with the owner's runs (`orchestration/eval/resend_probes/w4/owner_b1_runs.py`), the
  cancel is requested `(n - 1) x ceil(g / c) x c` after the first read that shows the excess,
  where n is `exit_no_trace_lookups`, g the counted-read gap above and c the cadence. With the
  defaults (`settle_seconds` 10, n 3, g 5 s): 10 s at a 1 s cadence (10 syncs), 12 s at 2 s and
  at 3 s, 10 s at the runtime's 5 s (2 syncs), 14 s at 7 s, 22 s at 11 s. It is never shorter
  than `settle_seconds`, and longer when the cadence does not divide g (up to twice the cadence
  when the cadence exceeds g). During that delay the resend's remainder is working beyond what is
  held (2 shares of 2 in the run); if it fills meanwhile, the account goes the other way by that
  much (residual 5).

  Then the bot cancels every order listed under the ref and confirms it by the broker's own
  order ids (`SURPLUS_EXIT_CANCEL_REQUESTED`, `CANCEL_CONFIRMED`: none of them listed, each in
  the completed orders), and the re-read that follows applies any fill that beat the cancel. The
  operator is told once per exit: `SURPLUS_EXIT_ORDER`, a record to acknowledge whose text says
  how many orders were listed, what was left and why, and that `SURPLUS_EXIT_CANCEL_UNCONFIRMED`
  for the same ref means the cancel is not confirmed (the record is raised before its journal
  row, so a crash between the two still tells once; review round 2, N3). Such an exit is never
  revived, and a FILLED exit never is, whatever its listed order has left.

  An unconfirmed cancel opens `SURPLUS_EXIT_CANCEL_UNCONFIRMED` once (its own kind since review
  round 2, S1: EVIDENCE, blocks new exposure in the instrument; meanwhile its remaining quantity
  counts as working, at least the remaining journaled on its last surplus row even when the exit
  itself has filled, so no stop is sized up beside it: round 3, S-B). The cancel is asked
  again whenever the order is listed, at most `SURPLUS_EXIT_CANCEL_ATTEMPTS` = 3 times per exit,
  then nothing more is asked. The record resolves only on a confirmed cancel or once the broker
  no longer lists those orders AND shows each of them in its completed orders
  (`SURPLUS_EXIT_CANCELLED`, whose evidence names how each ended: cancelled or filled; review
  round 2, N5), never on the order's absence from the open orders alone: before, a broker that
  listed and hid the order in turn raised and resolved the record at every listing. That
  confirmed end is broker evidence for every attempt of the exit only when it ended at least as
  many orders as the exit had submissions (`every_submission` in the row): only then may its
  stop come back for what is still held. Cancelling the resend alone proves nothing about an
  original the broker still hides, and a stop beside that original could open the other side.
  For a revived exit a confirmed surplus cancel is also its confirmed end (review S1). An exit
  the operator settled `NOT_AT_BROKER` or `CANCELLED` is treated the same when its order turns up
  listed (the settlement-contradiction rule also records `SETTLED_INTENT_CONTRADICTED`;
  cancelling the order only removes risk). The bounded mode does none of this and is unchanged.
  A broker that refuses every cancel of that order (review c20b as written: every request
  fails) leaves it working after the third request: `SURPLUS_EXIT_CANCEL_UNCONFIRMED` stays open
  (alerted, new exposure blocked) until the broker shows it ended; the operator cancels it by
  hand. The idea being flat does not resolve it (it is not one of the records the flat upkeep
  resolves), and no operator action does (EVIDENCE class). Only the broker's evidence does: a
  cancel the bot asks and confirms, or each order it named no longer listed and shown in the
  completed orders the bot reads (`lookup_horizon_seconds`, 6 h by default; at IBKR at most the
  day). Once those rows are older than that (and the order is not listed again), nothing
  resolves it: it stays open, and the instrument blocked, for good.

  **An exit beside an earlier exit that may still work (the owner's decision on c20a, round 2;
  completed in round 3; DECIDED 61, decision 5).** While `EXIT_CANCEL_UNCONFIRMED` or
  `SURPLUS_EXIT_CANCEL_UNCONFIRMED` is open for an exit, while an exit settled `NOT_AT_BROKER` or
  `CANCELLED` is not proven ended (above), and, under rule R, while an exit is of unknown outcome
  after a submission (the store counts it: decision 5 keeps the refusal while "a settled exit
  remains unproven" or the outcome is unknown "and the two orders could exceed the position"),
  its last known unfilled quantity counts as committed, listed or not (for a surplus record at
  least the remaining journaled on its last surplus row: an exit that has already filled still
  counts for its surplus order, round 3 S-B). So:
  * the idea's stop is never sized up or placed beside it (the owner's "count as committed");
  * a later exit of the idea that together with this idea's such exits could exceed THIS idea's
    own position (its ledger quantity, round 3 S-A; before, the contract's) is refused before its
    stop is touched or anything is sent (`EXIT_NOT_NETTED`, reason
    `UNCONFIRMED_EXIT_WOULD_OVERCOMMIT:<ref>=<qty>,...+<qty>><held>`); a CLOSE first cancels the
    listed earlier exits it replaces, as always, and one whose cancel it confirms no longer
    counts;
  * the account check counts, at contract level, every such exit on the contract's exit side
    that is not listed, not already counted as of unknown outcome and not just cancelled by this
    netting (each once); when they alone make the difference it returns the same code (round 3,
    S-A), so the owner's alert follows here too.

  If the refusal leaves shares of the idea without a working stop,
  `EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT` opens at once, before the refusal is recorded (round 3,
  N-g: a crash between the two cannot lose it). It is EVIDENCE, blocks new exposure in the
  instrument, is journaled once, and its text leads with the quantity held WITHOUT a working
  stop (the cycle's live count, followed), the unresolved order with its unfilled quantity and
  why it counts, and the action: check that order at the broker now for every client and cancel
  it by hand if it works; for an order of unknown outcome or settled and not proven ended, the
  release by its phrase (`RELEASE <ref> ABSENT_AT_BROKER_ALL_CLIENTS`, where it applies); what a
  hand sale while it may work risks (short by up to its unfilled quantity, capped at what is held)
  and how to attribute one. Before rule R an
  exit of unknown outcome made the later close fail only with `EXIT_EXCEEDS_UNCOMMITTED_POSITION`
  (a record to acknowledge, no alert). It resolves whenever no share is uncovered: no such exit
  counts any more (no exit of unknown outcome either) and the bot's stop covers every share
  (whatever the protection read before: round 3, S-C), or the idea is flat. Normal processing
  resumes when the broker's evidence or the applicable release resolves that order. The bot may then miss the publisher's close; the owner accepts that to avoid opening an
  unintended reverse position. When the earlier exit's end is later established, its stop comes
  back for what is held and the record resolves; if it fills instead, the idea goes flat.
* **An intent recorded but never submitted** (the process died between the write-ahead record and
  counting the attempt, `attempts` 0) is sent once its checks pass (an exit too, under rule R; a
  replacement only if its publisher exit still applies). An entry or add must still pass
  `validator.source_is_fresh` (the publication time is stored on the intent); otherwise it ends
  `REFUSED` with reason and open exception `STALE_AFTER_UNKNOWN_OUTCOME`.
* Before such a send of an entry or add, the entry checks run again at that moment: source
  freshness, `max_intent_age_seconds` (default 120 s), broker-quote sanity, the collar, the exposure
  caps, and the halt in `_submit`. Any failure ends it `REFUSED` with reasons
  `[STALE_AFTER_UNKNOWN_OUTCOME, <specific reason>]` and an open exception; nothing is sent. The
  redelivery path (`PRIOR_INTENT`) goes through the same `_resolve`.
* An unknown outcome older than `lookup_horizon_seconds` (default 6 h; IBKR executions cover the
  current day) can never be proven absent: it stays `UNRESOLVED` with an open
  `UNKNOWN_OUTCOME_BEYOND_LOOKUP_HORIZON` exception for a human, and is never resent.
* A definite submit error (a `BrokerError` that is not `AckLost`) is a known outcome: the intent
  ends `REJECTED` with reason `SUBMIT_ERROR` and is never resent.
* A lookup that fails leaves the intent `UNRESOLVED`.

Duplicate delivery of a post revision is stopped twice:

1. The replay's once-only ledger stops it first.
2. If a crash happened after the broker accepted the order but before the replay committed, the
   existing intent stops it. In that case `BrokerEventReplay` marks the action `INTENT_ALREADY_ON_RECORD`
   and the coordinator returns that intent's outcome. It never places a second order.

`HALTED` and `REFUSED` intents are terminal. A redelivered post does not retry them.

## Operator settlement

`execution/settlement.py` lets a human end what the coordinator never ends by itself (an entry or
add of unknown outcome, above all one beyond the lookup horizon). `settle_intent` declares one
intent `NOT_AT_BROKER`, `CANCELLED` or `FILLED` (quantity, average price) after the operator
checked the broker. Its own call only reads and records: it sends, amends and cancels nothing,
not even protective upkeep, which the next normal sync does. It reads first
(`sync(record_only=True)`), then refuses a declaration the broker
contradicts (the order or its fills visible, a fill outside the limit, off tick or increment, or a
resulting follower position the broker's cannot equal, allowing only for other intents of unknown
outcome in the contract). A declared fill goes through `apply_fill` (`exec_id = OPERATOR:<request>`)
so protection must then be confirmed at the broker like any fill. **A declared fill and the
broker's report of it are one fill**, whichever arrives first (before this
change the two were added together). The declaration keeps the operator's total for
the order (`declared_quantity`; executions the broker reported before it count towards that
total and never replace any of it). Each broker execution of that order, when `apply_fill`
applies it, first replaces the declared quantity still counted, in the same transaction; only
what exceeds it moves the order and the position. While the executions cover only part of the
declaration and the order is not over, the rest still counts (`DECLARED_FILL_PARTIAL`); once they
cover it, or the order's completed row shows it over, the ledger holds exactly the broker's
executions (`DECLARED_FILL_REPLACED`), and a declared remainder no longer counted moves the
position back with the order's own sign. For an EXIT that give-back is gated
(`_give_back_gate`): the shares come back only when the broker's position in the contract,
every idea in it counted and confirmed over the reconciliation window (the same value on
`exit_no_trace_lookups` spaced reads over `settle_seconds`; a restart or a failed read starts it
again), holds what the ledger would then hold with every other intent of unknown outcome in the
contract counted as not filled: when shares come back, such an intent counts only as possibly
filled, never as filled (correction 2; before, the allowance the settlement's own check makes for
those intents could decide a give-back and, with a declared rest of two or more, leave the ledger
above the broker for good when that intent never filled); `SETTLEMENT_DIFFERS_FROM_BROKER`
(`QUANTITY_DIFFERS`) then says so, and that the position is the whole contract's, so what it
holds may be another difference in the contract. When that position agrees with the declaration, the rest
stays counted for good (`KEPT`, journal `DECLARED_FILL_KEPT`) and
`SETTLEMENT_DIFFERS_FROM_BROKER` says that the operator declared N, the broker's executions show
M and the order over, and the broker's position agrees with the declaration (blocking,
CLEAR-class; a later execution of that order replaces the kept rest, and the record closes).
Unconfirmed, agreeing with neither, unable to tell the two apart beside orders of unknown
outcome, or holding the given-back ledger only if such an order has filled (`AMBIGUOUS`), the rest
stays counted, `OPERATOR_SETTLEMENT_UNVERIFIED` says why and blocks (journal
`DECLARED_FILL_HELD`, once per change of its text), and every sync looks again; when the ledger is
thus kept below the broker's position, the record says that a share the broker holds beyond it may
be without a stop of the bot's (a partial give-back is not built). A correction that gives an
exit's declared shares back follows the same rule on its one position read: refused
(`BROKER_POSITION_HOLDS_IT_ONLY_IF_FILLED`, naming the intents) when only such an intent's fill
would make the position hold them. So a give-back never takes the contract's ledger above the
broker's position as confirmed over the window (or, for a correction, as read). That is what the
rule guarantees, and no more: the position is the broker's as read, and reads that agree while
all are stale (a fill missed by both the execution list and the position read) look like a true
position; and the allowance still decides between keeping a declaration (`KEPT`) and holding it,
so a position that fits the declaration only if another intent of unknown outcome filled is taken
as agreeing with it. A kept declaration moves nothing, and its record blocks the contract, but if
that intent never fills the ledger stays off the broker's position (above it when that intent was
a sale for a long idea, or a buy for a short one) while the `KEPT` record says the position
agrees, and `KEPT` is not looked at again. The operator's first settlement is checked on one read
with the allowance, as before. An entry's rest still goes at once: the ledger then falls to the broker's
executions, below the broker's position if the operator was right, never above it. While held,
the record names any of the idea's own protective orders working for more than the broker
holds: such an order is left working, with `UNPROTECTED_POSITION` open, until the lower position
is confirmed over the window, then resized to it (cancelled when nothing is left to cover), as
the protection check does for any position read (a read alone never lowers protection). Each
row's writes, its record and its journal rows are one transaction. A settled exit's executions
arrive only under its own order reference, in both exit modes, so a broker report can replace
only that exit's own declaration, recorded by this version, and is never counted on top of it (a
declaration an earlier version recorded is deliberately never replaced; below): an exit intent
has one order row, written ahead under the intent's ref (`_record`;
an exit has no child), and every execution is applied to the row of its own ref (`sync`); a
resend rebuilds exactly the recorded refs (`_rebuild`); the bounded mode never sends a submitted
exit again (`_exit_not_resent`) nor an expired one (`_cancel_expired_exits`), and the publisher's
exit sent again after an expiry is a new action under its own ref (`order_ref_for`), settled by
its own ref; rule R's replacement (`<ref>.R1`, its own intent and row) exists only in the default
mode and is never sent for an exit the operator settled `FILLED` (`OPERATOR_SATISFIED`). Before, the broker's
execution was applied on top of the declaration and the declaration was then dropped with an
entry's sign: an exit's position was reduced twice (3 held, a reduce of 1 settled FILLED: 3, 2,
then 0 while the broker held 2; the bot's stop cancelled; no record), a full close opened a false
`LEDGER_REVERSAL`, and an entry's ledger held both for a moment inside the sync (its `FILL`
row). This is the store's own rule, in both exit modes. Every declared row this version writes or
re-bases carries a mark (`exec_fills.declared_rule = ORDER_TOTAL`). A declared row an earlier
version wrote has none: that version kept the declared part, not the order's total, applied the
broker's executions on top and moved a remainder with an entry's sign, so such a row cannot be
read with this rule. From the first sync after the upgrade, every one of them that is not finished
(`DECLARED` or `PARTIAL`) is named by a blocking `DECLARED_FILL_FROM_EARLIER_VERSION`
(`_earlier_declarations`, CLEAR-class): its quantities are left alone (the evidence pass and
`apply_fill` pass it by) and the broker's executions of its order wait, unapplied, while it is
open. The operator ends it either with the order's total (`settle <ref> FILLED`, accepted only if
the follower position, every execution of the order applied, then agrees with the broker's; it
re-bases the row and resolves the record in one transaction) or with a clear once the contract
reconciles clean as it stands, the waiting executions aside (the ledger is kept; the row is
re-based so that they replace it and move nothing). A row an earlier version finished
(`REPLACED`) is not touched. When an execution replaced part of a declaration, its `FILL` row says what moved the ledger and what was replaced (and which declared row), and a `LEDGER_REVERSAL` it opens gives the quantity that moved, the one replaced and the declared row; a fill that moves nothing keeps the position's protection. A declared remainder whose change would take the idea through zero opens `LEDGER_REVERSAL` (`REVERSED`) as `apply_fill` does, never a silent zero, and a correction that would take an exit through zero is refused (`EXIT_FILL_EXCEEDS_FOLLOWER_POSITION`). The average price is replayed from the fills still counted in the order they were executed (an exit lowers the quantity it weighs), as `apply_fill` builds it fill by fill; it feeds the risk gates. At its first sync each process checks that every order row's filled quantity equals the sum of the store's fills for it; an order where they differ opens `ORDER_FILLS_DISAGREE` (blocking, CLEAR-class). The settlement opens
`OPERATOR_SETTLEMENT_UNVERIFIED`, a blocking kind that only `lift_verified_blocks` resolves, never
in the call that records the settlement, after a full successful sync and a reconciliation with no
blocking discrepancy in that contract. After `NOT_AT_BROKER` or `CANCELLED` it also needs the
exit-resend evidence rule after the settlement (settle period, `exit_no_trace_lookups` no-trace
lookups spread over it). Broker evidence for such an intent later opens
`SETTLED_INTENT_CONTRADICTED` (blocking, a safety discrepancy in reconciliation, CLEAR-class;
cleared only once the contradicting order is terminal at the broker and the contract reconciles
clean).
`clear_exception` (a `LEDGER_REVERSAL`, verified the same way) and `acknowledge_exception`
(records that block nothing) complete the set; `operator_catalog.py` classes every exception kind.
Every action, applied or refused, is journaled with its before and after state.

In the default exit mode an exit settled `NOT_AT_BROKER` or `CANCELLED` keeps its
`OPERATOR_SETTLEMENT_UNVERIFIED` while it still counts as committed (not proven ended by the
broker, not released below), also once the idea is flat: a fill of it would then open the other
side. For a flat idea that record's text says so (`SETTLED_EXIT_WHILE_FLAT`, journaled once per
change): the idea is flat; the order may still execute; if it does the account is short (or long)
by up to its unfilled quantity; check it at the broker for every client, cancel it if found, then
release it. A flat idea's settled exit is also checked for the broker's proof of its end (before,
it was skipped once the idea was flat and so counted for the contract for good).

### The two operator releases (the owner's decisions 61 point 3 and 62; default exit mode only)

Both are in `execution/settlement.py`, follow the contract above (the call reads the broker and
writes the store; it sends, amends and cancels nothing; the next normal cycle does the
protective upkeep), are idempotent on the request id, and are refused in the bounded mode
(`RELEASE_NOT_APPLICABLE:BOUNDED_MODE`: the paper experiments keep their pinned behaviour). Each
journals its fixed event with `status` APPLIED or REFUSED (a refused request is that same event
with status REFUSED and its reasons; every reader takes only APPLIED), so an automatic process can
see that an operator took the exit over.

**`release_exit_absent`: the position is intact** (`RELEASE <ref> ABSENT_AT_BROKER_ALL_CLIENTS`).
It applies to a REDUCE or CLOSE that is either of unknown outcome after a submission and held back
(`UNKNOWN_OUTCOME_EXIT_NOT_RESENT` open), or settled `NOT_AT_BROKER` / `CANCELLED`, not contradicted
by the broker since and not proven ended. Nothing else (`RELEASE_NOT_APPLICABLE:<why>`): not an
exit, never submitted, not held back yet, contradicted, nothing unfilled, already proven ended.
The call:
1. reads (`sync(record_only=True)`, then open orders, executions, completed orders and positions)
   and refuses when the broker shows anything under the ref (`BROKER_SHOWS_ORDER`: the broker's
   evidence decides it, there is nothing to attest), or when an earlier attestation of the exit
   exists (`ALREADY_RELEASED`);
2. records `OPERATOR_RELEASE_ATTESTED` (order_ref, status APPLIED). An exit not yet settled is
   settled `NOT_AT_BROKER` in the same transaction through the settlement path, with its checks
   (fills already applied: refused; a ledger the broker's position cannot equal, allowing for
   other intents of unknown outcome: `BROKER_POSITION_CONTRADICTS_NOT_AT_BROKER`), so only one
   state exists afterwards. The transaction takes the store's write lock and reads the attestation
   and the intent's state again inside it.

The attestation stands in for ONE condition of the settlement rule above, the terminal records.
In the normal cycle (`_prove_settled_exits`) the broker must still show: the position in the
contract equal to the ledger's, corroborated over the window, the window counted from the
attestation (`exit_no_trace_lookups` spaced reads over `settle_seconds`, only reads made at or
after the attestation row's time; a restart starts it again, quietly); every working order on
the exit side the bot's own; nothing under the ref since the attestation; and for an exit seen
working after its end, the bot's own confirmed cancel (as without a release). Then
`ATTESTED_EXIT_RELEASED` is journaled once and the exit stops counting as committed. When that
is: the release call's own read (`sync(record_only=True)`) is made just before the attestation
row is written, so on a real clock it does not count; the first counted read is the next
cycle's, and the release takes effect about `settle_seconds` after that cycle, about one cycle
later than `settle_seconds` after the release (at the defaults and the runtime's 5 s cadence:
in the cycle about 15 s after the one that applied the release, not 10 s). A clock that does not
move during the call (the simulated clock of the tests) counts the call's own read, so there it
takes effect `settle_seconds` after the release. What follows is the normal upkeep only:
the bot's stop is placed again (a CLOSE whose netting cancelled it, `_restore_stop`) or sized up (a
REDUCE) for the uncovered quantity, nothing when the idea is flat; the verification block lifts
on its own evidence. **The attestation alone never triggers a replacement or any order other than
the bot's own protective stop**: the exit is never sent again. A later publisher exit for the
idea is then processed normally.

Anything under the ref seen at the broker after the attestation voids it for good
(`ATTESTATION_VOID`, journaled once): before it took effect, the release never takes effect;
after, the order counts again through the settlement-contradiction rule
(`SETTLED_INTENT_CONTRADICTED`, whose text then says the attestation is void and that the bot's
restored stop may work beside the order). The stated risk is the owner's own check: if the order
was live but hidden and fills after the stop is back, the account can go short by the exit's
quantity (the hidden fill plus the bot's stop, if the price reaches the stop before the fill is
reported), shown by `LEDGER_REVERSAL` and `SETTLED_INTENT_CONTRADICTED`; if the fill is reported
first, the idea is flat and the stop is cancelled.

**`attribute_executions`: after a manual exit** (`ATTRIBUTE <idea> <exec_id>=<qty>,...`, ids
sorted). The owner allocates the broker's own executions to one idea. Each id must be in the
broker's executions now (IBKR: the current day), in the idea's contract, on its exit side, and
not an execution of one of the bot's own orders (a ref the store knows, or the bot's `TB-`
prefix: the normal path applies those). The quantity is that idea's TOTAL allocation of that
execution; one execution may be split between ideas sharing a contract. An allocation (execution,
idea) exists at most once and is never amended: a second request naming the same pair, with any
quantity and any request id, is refused `EXECUTION_ALREADY_APPLIED`, as is one that would take
the execution's allocations past its quantity. Never more than the idea holds
(`ATTRIBUTION_EXCEEDS_IDEA_POSITION`); never a ledger moved further from, or past, the broker's
position in the contract (`ATTRIBUTION_NOT_SUPPORTED_BY_POSITION`). Applied: per execution, one
fill at the broker's own price and time (`apply_fill`, exec id `ATTRIBUTED:<exec>:<idea>`), one
row in the append-only `exec_attributions` table (UNIQUE per pair) and one
`OPERATOR_EXECUTION_ATTRIBUTED` row (idea_id, exec_id, quantity, price, status APPLIED), all in
one transaction. That transaction is `BEGIN IMMEDIATE` (`ExecutionStore.tx_immediate`): it takes
SQLite's write lock before the caps are read again inside it (the pair, the execution's
allocations, the idea's holding, and the contract's ledger for the position cap, against the
broker's position the call read just before; the transaction itself makes no broker call), so a
second request (another connection or thread on the same file) waits until the first has
committed and then reads its allocation and the ledger it moved; exactly one of two requests for
the same remaining quantity is applied, and of two requests that each pass alone but together
would move the ledger past the broker's position, the second is refused
(`ATTRIBUTION_NOT_SUPPORTED_BY_POSITION`). A crash
anywhere inside leaves nothing of it; a replay answers with the recorded result.

The next normal cycle reconciles protection as after any fill: a flat idea's stop and target are
cancelled and its records resolved (the sync visits an attributed idea that the upkeep would not
otherwise visit, `_attributed_upkeep`); a partly exited idea's stop is sized to what is held, less
what unresolved orders may still sell. An execution the bot's cover rule had used to explain a
lower position (`EXECUTION_ATTRIBUTED`, which moved a stop, never the ledger) may be attributed
afterwards; an attributed execution explains nothing again. If the idea is flat but an exit of it
may still execute, that exit's own record stays open and blocking (`OPERATOR_SETTLEMENT_UNVERIFIED`
for a settled exit, `UNKNOWN_OUTCOME_EXIT_NOT_RESENT` for one of unknown outcome, opened by the
attribution itself when it was not yet open) until the broker proves its end or the release takes
effect.

What remains (stated exactly): the attestation rests on the owner's check of every client; the
attribution rests on the owner naming the right idea (in a contract two ideas share, the ledgers'
sum agrees with the broker either way). In a shared contract, until the attribution the cover
rule may cut the other idea's stop once the reconciliation window confirms the lower position (it
shares the broker's position out in idea order): that idea's alert says so, and its stop comes
back at exactly what it holds in the sync after the attribution makes the ledger agree with the
broker (rule R's return of a cut stop, above). An execution older than the broker's executions
report (IBKR: the day) can no longer be attributed. The release does not apply to an exit whose
executions the broker shows (case D, above); once its executions age out of the report, the
release is refused because the ledger applied fills of it (`LEDGER_HAS_FILLS_OF_THIS_ORDER`).

## Integration seam

`PaperEventReplay._execute_group(...)` is the seam. It is a no-op in the base class and is called
only for a group whose every action the gateway approved. The default mock path is unchanged.
`execution.replay.BrokerEventReplay` overrides three things:

* `_execute_group`, to send each action to the coordinator, in order. In a multi-action group, the
  first member that does not end `EXECUTED` stops the group. Every later member is `HOLD`
  (`PARTIAL_GROUP`) and never sent, and a `PARTIAL_GROUP` exception is opened;
* `_load_ideas`, so the gateway sees the follower ledger;
* `process`, to run `recover()` first, so a stop that fired between posts is already applied.

`SignalPipeline` (Sprint 1) is not wired. It supports neither ADD nor MODIFY nor revisions.

## Reconciliation

`reconcile.reconcile(store, broker, now=...)` is read-only. It returns these kinds of discrepancy:

* `UNEXPLAINED_BROKER_POSITION`
* `LEDGER_POSITION_MISSING_AT_BROKER`
* `QUANTITY_MISMATCH`
* `POSITION_WITHOUT_PROTECTIVE_STOP`
* `ORPHAN_WORKING_ORDER` (unknown ref, a child of a flat idea, an oversized child, or a working
  order under a halted, refused or rejected intent)
* `UNAPPLIED_EXECUTION`
* `INTENT_STUCK_UNRESOLVED`
* `BROKER_UNREADABLE`
* `WORKING_ENTRY_ON_CLOSED_IDEA` (an entry or add still working while its idea is closed,
  reversed, or has a CLOSE in flight)
* `PROTECTIVE_STOP_INVALID` (the stop is not a STP, is on the wrong side, or, when a quote is
  available, is not below the bid for a long or above the ask for a short; break-even and
  profit-locking stops are valid)
* `STOP_PRICE_MISMATCH` (the working stop's price differs from the ledger's confirmed stop)
* `PARTIAL_GROUP` (an open `PARTIAL_GROUP` exception)

Quantities are compared per contract (`Discrepancy.contract_key`), never per symbol.

The stop is expected to cover the idea's cover, which is its quantity less the working exits. A
position fully committed to working exits is reported `POSITION_WITHOUT_PROTECTIVE_STOP`.

A discrepancy counts as explained when an open exception record covers it. `report.clean` is
`False` while any discrepancy is unexplained, and also while a safety discrepancy exists even if it
is explained: `POSITION_WITHOUT_PROTECTIVE_STOP`, `PROTECTIVE_STOP_INVALID`,
`STOP_PRICE_MISMATCH`, `WORKING_ENTRY_ON_CLOSED_IDEA` or `PARTIAL_GROUP`. These are listed in `report.blocking`.

## The simulated broker

`SimBroker` runs in strict mode by default, and the coordinator, replay, service and reconciliation
tests, the mock service and both demos all use it. In strict mode:

* there is no reduce-only clamp, so an oversized exit really reverses the position;
* children keep their submitted quantity, and only a sibling's complete fill cancels them;
* `executions()` covers the current UTC day;
* `cancel` and `modify` pass through a pending state. They take effect after `pending_seconds`, at
  the next broker interaction. Until then the order can still fill; `script_next_cancel` /
  `script_next_modify("FILL_FIRST")` make the fill win;
* `open_orders_lag_seconds` can hide fresh orders;
* bracket children are PreSubmitted until the parent fills; with `children_stay_presubmitted` they
  stay PreSubmitted while working afterwards (and still trigger);
* positions and quotes are keyed by contract; `register_contract` makes a derivative resolvable;
  orders off the contract's tick or size increment are refused; `expire_day_orders()` ends a
  session.

`strict=False` keeps the old, kinder model for the SimBroker's own unit tests.

## Plugging in a real broker

Implement `broker.Broker`:

* `resolve` maps to `reqContractDetails`, which gives the conId.
* `quote` maps to `reqMktData`, with the market-data type mapped to `QuoteQuality`.
* `submit` places the parent with `transmit=False` and the last child with `transmit=True`. The
  children use `parentId` and share an OCA group. `orderRef` is set on all of them.
* Exits are plain LMT orders. The coordinator nets them itself and does not depend on any
  broker-side reduce-only behaviour.
* `modify` re-places the order under the same orderId, which the adapter finds through its open
  orders by `orderRef`.
* `cancel` maps to `cancelOrder`.
* `open_orders` maps to `reqAllOpenOrders`.
* `executions` maps to `reqExecutions`.
* `completed_orders` maps to `reqCompletedOrders`.
* `positions` maps to `reqPositions`.

Raise `AckLost` whenever the outcome of a request is unknown, for example on a timeout or a
disconnect after sending. Return `UNKNOWN` rather than guessing a status. The coordinator, ledger,
recovery and reconciliation then need no change. `completed_orders` maps to `reqCompletedOrders`
(apiOnly). One known gap for that adapter: `open_orders()` can lag a fresh submission, so the adapter
should settle before answering. Entries are never resent after an unknown outcome, and neither are
exits (rule R): once the broker's own records prove an exit ended, its one replacement goes under a
new ref, as described above. Fill `ContractRef.multiplier`, `min_tick` (IBKR `minTick`),
`size_increment`, `expiry` (`lastTradeDateOrContractMonth`), `strike`, `right` and `con_id` from
`reqContractDetails`, and report `BrokerPosition.avg_cost` per unit (IBKR multiplies it).

Price conditions are optional (`broker.ConditionalOrders`). A broker that offers them implements
`supports_price_conditions()` (True), `reference_quote(contract)` (a quote of an index, spot or
other reference contract) and `modify_condition(order_ref, trigger_price=...)`. It also echoes
`BrokerOrder.condition` on open orders. Without these, REFERENCE_TRIGGER entries are refused
before submission, reference quotes read as UNAVAILABLE, and protection is never confirmed for such
a position. `PriceCondition` maps to IBKR `PriceCondition` (conId, exchange, isMore, price) on an
order whose type is the condition's `released_order_type`.

Run the demonstration with `PYTHONPATH=src python scripts/run_mock_lifecycle.py`.
