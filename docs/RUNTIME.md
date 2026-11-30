# Runtime service (mock and shadow modes)

`src/tradingbot/runtime/` runs the pipeline as one restart-safe service:

```
source -> TklInterpreter -> mapping policy -> BrokerEventReplay.process -> SimBroker -> reconcile
          (+ private      (HOLD anything      (recover, gate_source,                    heartbeat,
           lexicon)        not DIRECT)          gate_action, coordinator)                 dashboard
```

Two modes are accepted, and in both every order, fill, position and the account are simulated by
the strict `SimBroker`: `mode = "mock"` (a static invented market) and `mode = "shadow"` (real
read-only IBKR paper quotes, see "Shadow mode" below). There is no route to an order-capable broker.

## Run it

```
PYTHONPATH=src python scripts/run_service.py --config ~/.config/tradingbot/runtime.toml
PYTHONPATH=src python scripts/run_service.py --config runtime.toml --once
PYTHONPATH=src python scripts/run_service.py --config runtime.toml --source replay:posts.jsonl
PYTHONPATH=src python scripts/run_mock_service_demo.py      # invented posts, kill + restart
PYTHONPATH=src streamlit run dashboard/app.py                # page "Execution"
```

Exit codes: 0 clean stop, 2 config refused, 1 unhandled fault. The dashboard reads the config named
by `TRADINGBOT_RUNTIME_CONFIG` (default `~/.config/tradingbot/runtime.toml`).

## Config

One TOML file; `config/runtime.example.toml` documents every key. Unknown keys, a missing required
table (`paths`, `source`, `service`, `policy`, `execution`) or any mode other than `mock` or
`shadow` refuse to start. **The config fails closed (review F4):** every size, cap, collar, freshness and timing value
the service uses must be written out, or the service refuses to start and names each missing key
(`config.REQUIRED_KEYS`). Nothing that sizes or bounds an order runs on a default. Relative paths
resolve against the config file.

* `[paths]`: `state_dir` (runtime, execution, replay and SimBroker SQLite files, `heartbeat.json`,
  `notifications.log`), `halt_file`, `mapping_file`.
* `[source]`: `kind = "replay"` (`file`, optional `compression`, `lag_seconds`,
  `expected_author_id` for G0 archive records) or `kind = "x_timeline"` (`author_id`, `token_file`,
  `client_file`; both private files, mode 0600 in a 0700 directory outside cloud storage).
* `[service]` (all required): `cadence_seconds`, `max_backoff_seconds`, `failure_alert_after`,
  `stuck_after_seconds`.
* `[policy]` (`MockPolicy`; required): `quantity`, `quantity_per_add`, `max_price_deviation_pct`,
  `max_spread_pct`, `max_notional_usd`, `max_signal_age_seconds`, `max_quote_age_seconds`,
  `max_instrument_exposure_usd`, `max_aggregate_exposure_usd`.
* `[execution]` (required): `expected_account` (the coordinator refuses any other account),
  `max_submit_attempts`, `settle_seconds`, `exit_no_trace_lookups` (at least 3),
  `max_intent_age_seconds`, `max_exit_intent_age_seconds`, `lookup_horizon_seconds`,
  `confirm_attempts`, `confirm_wait_seconds`.
* Optional: `[interpreter] lexicon_path, review_log_path` (see "Vocabulary review"),
  `[interpreter] follow_confirmed_positions` (default `false`, see "Confirmed positions"), `[interpreter]
  hold_possibly_not_own_entries` (default `false`; see "Possibly not the publisher's own entry"), `[notify] channels, macos, realert_seconds,
  alerts_file`, `[service] source_stall_after_seconds, activity_window_utc,
  heartbeat_stale_after_seconds` (alerting only), `[service]
  lockout_clear_requires_full_reconnect` (default `true`, see `docs/OPERATIONS.md`), `[mock]
  account, quotes` (a static simulated market).
* Optional `[risk]`: the owner's risk-gate table (`docs/RISK_GATES.md`). Absent (as shipped): the
  fixed cash baseline (long cash stock or ETF only; no borrowing, short sale, future, option or
  CFD). Present: complete or the service refuses to start (field paths only, never a value), and
  every numeric gate is on; the simulated account then starts at the table's `allocated_equity`
  and carries each family's `margin` figure. `funded_authorization` is refused. The risk policy
  is its own table, never a `[policy]` key. The shipped examples carry no `[risk]` values.

## Sources and the cursor

`poll()` returns posts after the committed cursor and does not move it; the service commits each
post only after it is processed and journaled. A restart re-polls exactly the uncommitted posts.
A post processed but not committed before a crash is replayed as a recorded duplicate: no second
order. `XTimelineSource` starts with a baseline (posts that existed before the first run are never
acted on; an empty first page still sets a baseline time, used as `start_time`, never id "0"),
reads every page since `since_id` (more than `max_pages` raises `SourceGap`), marks a
note-less ellipsis-terminated body incomplete, maps edits to revision N of the original post,
marks posts by any other author unverified, and backs off on 429 until the reset. The service also
records its first-start time and never acts on a live post published before it
(`POST_BEFORE_FIRST_START`: consumed and journaled by identity, not processed).

## Mapping policy

`config/instrument_mapping.toml` (version 2) maps each source asset family to a reference series,
an execution instrument and one price-basis treatment (`DIRECT`, `BASIS_SHIFT`,
`REFERENCE_TRIGGER`, `UNSUPPORTED`), with an owner approval. Only an approved entry executes. One
ships approved: TLT, quoted in its own price, with the version-1 behaviour unchanged. An unmapped
family is held with `UNSUPPORTED_INSTRUMENT_MAPPING`, an unapproved one with `MAPPING_NOT_APPROVED`,
and an unselectable contract with `CONTRACT_SELECTION_AMBIGUOUS`, `CONTRACT_MONTH_UNRECOGNISED`,
`OPTION_TERMS_INCOMPLETE` or `OPTION_STRATEGY_NOT_SINGLE_LEG`. Approval governs new exposure only:
an open idea whose family loses approval can still be reduced, closed and protected on the terms
recorded when it was opened (`OPEN_UNDER_REVOKED_MAPPING` on the Execution page). An index or spot
level is never sent as the price of another instrument. The Execution page lists each family's
coverage. See `docs/MULTI_ASSET_MAPPING.md`.

## What is held, and why

Every action whose outcome is `HOLD`, `BLOCK`, `REFUSED`, `HALTED`, `UNRESOLVED`, `EXCEPTION` or
`REJECTED` becomes a `SIGNAL_<status>` exception with the gateway's or the coordinator's reason
codes: unsupported mapping, edits (`SOURCE_EDIT_REQUIRES_REVIEW`), unverified or truncated
posts, stale sources or quotes, collar or exposure breaches, the halt, unknown broker outcomes,
and the risk gates (`RISK_GATES_FAILED` followed by every failing gate's codes).
Commentary (`NO_TRADE`) and recaps (`RECONCILE`) are journaled, not held. Nothing held is traded.

## Confirmed positions (`[interpreter] follow_confirmed_positions`, default off)

The interpreter keeps the publisher's book as it read it: a close the publisher stated is recorded as
stated, also when the bot did not carry it out (the close was held, halted, blocked, rejected by the
broker, or the reading was wrong). The bot's confirmed position is a different thing: the execution
ledger, which moves only on broker fills. With the key absent or `false` (as shipped) an exit or stop
change that follows a stated close finds no open idea and is held (`NO_OPEN_IDEA_IN_CONTEXT`), while the
shares and their stop stay at the broker.

With `follow_confirmed_positions = true` the interpreter also reads the ledger (read-only, one snapshot
per post): a later CURRENT CLOSE, REDUCE or MODIFY on an asset (and side, when stated) where the
publisher's book has no open idea refers to the one idea whose close the publisher stated while the
ledger still holds its shares on that side. The gateway then decides it with every usual check
(freshness, spread, side, widening, stop beyond the market, the halt). Several such ideas hold
(`MULTIPLE_CONFIRMED_POSITIONS_OF_STATED_CLOSED_IDEAS`); none keeps `NO_OPEN_IDEA_IN_CONTEXT`. An ADD
never refers to a stated-closed idea. The publisher's book is not changed by this rule. It changes what
executes unattended: only the owner turns it on.

**A past-tense report of an exit is never an order for such a lot.** A clause that reports an exit
(underlying CLOSE or REDUCE in the past tense: a fresh announcement such as "we closed", a stop-triggered
report, a recap) where the bot holds a lot of an idea the publisher stated closed stays a report: read
`RETROSPECTIVE`, journaled `RECONCILE` (`HISTORICAL_REPORT_NO_ORDER`), no order, and the lot's working
stop and target stay exactly as they are (same orders, same prices). This holds wherever the bot holds
such a lot on the report's asset and side: where the publisher's book has no open idea there (the
situation of the first rule: the reading is then the one the switch-off build gives), and where it has an
open idea the bot never took, which the report reconciles and closes in the publisher's book (for a stock
or fund the reopening rule below; in a month-selected family it may be another contract month); the
bot's lot is not touched. Instead the operator is told, once, by the alert
`EXIT_REPORTED_POSITION_STILL_HELD` (key `EXIT_REPORTED_HELD:<idea id>`, one per lot;
docs/OPERATIONS.md). Identifiers, codes and numbers only, never post text.

*How it is raised.* The handling of the post only records: each report of such a lot (post id, revision,
clause) is stored in the runtime store (`kv` entry `exit_reports_of_held_lots`) with one journal row
`EXIT_REPORT_RECORDED`, in the same transaction as the post's signal. A failure or a crash at any point
of the handling therefore neither loses a report nor records one twice (the retry finds it recorded; a
post that failed before its signal was stored is recorded on its retry), and a duplicate delivery writes
nothing. The per-cycle check is the one place that opens, refreshes and resolves the alert, from that
stored state: it opens the alert while the ledger holds the lot (an alert no channel accepted yet is
delivered again), never notifies it a second time (no re-alert on the `realert_seconds` schedule
either: it stays open and visible), and rebuilds its text from the ledger as it is now: the quantity
held, whether a confirmed stop works (its order ref and price) or not, how many reports and the first
one's ids, and what a later current instruction of the publisher would do there (it acts on this lot;
or, with several such lots on that asset and side, it is held as described below; or the publisher's
book has its own open idea there, which it refers to; or, with the key off, nothing acts on the lot). A
changed text is stored without a notification. It resolves in the first cycle in which the ledger no
longer holds the lot (a later close the gateway executed, the stop filled), and the record is dropped; a
later discrepancy (another lot) opens it again and notifies. With two or more such lots, each gets its
alert. No report is kept from a lot: every report is recorded for each lot it names, and the alert
text says how sure the match is. A report counts plainly only when all of these hold: its clause referred
to no idea of the publisher, or to this lot's own idea; in a month- or strike-selected family, it names
no month or only the lot's own month in a contract-month form ("Jul 2026", "the Jul contract", a month
code, "2026-07"); naming no month and referring to no idea, it does not follow the publisher's stated
close of another idea on this asset and side, stated after this lot's idea's close (the report then most
plausibly concerns that idea); and it was recorded for no other lot, unless it referred to this lot's
own idea, or names this lot's month and not the other's. Any other report counts with a caveat in the
alert text:
- one whose clause referred to another idea of the publisher, named in the text ("referred to another
  idea of the publisher"): for example a stop-triggered report or a recap of the publisher's open idea in
  another contract month, which the report closed; for a stock or fund, the publisher's reopened idea of
  the reopening rule below, which is not this lot's idea although an exit of it would act on this lot;
- one that follows the publisher's stated close of another idea on this asset and side, later than this
  lot's idea's, named in the text (the latest such idea; "came after the publisher stated the close of
  another idea"): for example a recap after a current close of the publisher's June idea, on a July lot,
  or, for a stock, after a current close of the reopened idea that the reopening rule took to this lot
  and the gateway refused;
- one recorded for another lot too ("also recorded for another lot held then on this asset and side":
  the clause names no idea and no month that tells the lots apart);
- one that names only readable contract months other than the lot's ("Aug 2026", "the Aug contract",
  "QOFQ6") ("name only contract months other than this lot's");
- and one whose month cannot be matched to the lot's ("name a contract month not matched to this
  lot's"): several months including the lot's own; a month with a two-digit number that may be a day
  ("Jun 30"); a day before a month and year ("30 Jun 2026"); a month directly after a word about when
  something happened ("opened in Jun 2026", "since March 2026", "mid-Jun 2026"; a closed, generic list,
  so other wording about time is read as a contract month); a full date; a month word that is not read
  ("July"); or a number shaped like a month that is not read ("2026-08/2026-09", "202608/202609",
  "30/06/2026", "20260819", "08/26"). A number with a decimal point, such as a price, or a fraction in
  16ths, 32nds or 64ths is never one; another fraction with a two-digit denominator ("1/10") is, and a
  six-digit number from 200000 to 209999 is read as a year and a month (as the contract-term reader
  reads it): either only makes the wording conditional.

When the ledger records no contract month for the lot, every report that names a month carries a caveat
saying so. A report on a lot whose family has a single contract (a stock or fund whose contract is
recorded) is never read for a month. When every report of a lot carries a caveat, the alert does not
state that the publisher reported an exit of this idea: it says the report "may concern this idea",
followed by the caveat; a later report that counts plainly makes it state it (the text is refreshed
without a new notification). The caveats are decided when a report is recorded, from the publisher's
book as the interpreter holds it then. A limit: if handling a post fails after the interpreter advanced
its book and before the post's signal was stored, the retry in the same process reads the report
against the advanced book, in which the failed post already closed the idea it reported. A report that
referred to another idea is then recorded with the caveat that it came after that idea's close, not
that it referred to it; a caveat that rests only on the book as it stood before the post could be lost
(a runtime-store failure in that window only; wording only, never an order). The alert names the
publisher's code for the asset.

*If the check itself fails.* The per-cycle check never stops the cycle. A failure while deciding about,
building or refreshing one lot's alert is contained to that lot: every other lot's alert opens,
refreshes and resolves as usual in the same cycle, and the failing lot's alert is neither opened,
refreshed nor resolved while the check fails for it (once the ledger no longer holds a lot no text is
built for it, so its alert resolves even when its text could not be built before). Each failure has its
own alert `EXIT_REPORT_CHECK_FAILED`, open while it lasts and re-notified on the usual `realert_seconds`
schedule. One per failing lot (key `EXIT_REPORT_CHECK:FAILED:<idea id>`) names the lot, the error type
and how many of its recorded reports wait, so a lot that starts failing while another already fails is
notified at once; with several failing lots the operator gets one message per lot, and one re-alert per
lot on that schedule. One (key `EXIT_REPORT_CHECK:FAILED`) is open while the check fails as a whole (no
lot is evaluated, and the failing lots' alerts stay open through it; it says how many reports wait in
all), and one (key `EXIT_REPORT_CHECK:RESOLVING`) while only its shared resolution step fails (every
held lot was handled; the step first resolves the alerts of lots the ledger no longer holds, then stores
the reports without theirs, so while it fails such a lot's recorded reports are kept and its alert may
stay open). Each failure is journaled when its alert opens and when it resolves (`idea_id`, or `scope`
`WHOLE` or `RESOLVING`), never per cycle; it resolves at the first cycle in which that failure is gone,
when the waiting lot's alert opens once (with the key on). Recording happens
while the post is handled, before its signal is stored: a fault that repeats on one post holds back the
later posts, as any pipeline fault does (`PIPELINE_FAILURE`). The stored reports keep one id per report
(about 14 bytes) while the lot is held and are dropped when it is flat; there is no cap, because a cap
would also drop the ids that keep a retried post from being counted twice.

The same alert opens when a report itself closes an OPEN idea in the publisher's book (a stop-triggered
report or a recap of an idea the bot holds: both reconcile only, as on `main`) and the ledger still holds
that idea's shares after the post: from then on it is a lot of a stated-closed idea. If the bot's own stop
has filled by then, nothing is raised; if its fill reaches the ledger only in a later cycle, the alert
opens once and resolves in that cycle (not suppressed: delaying the alert would delay it for a lot that
is really held). A fresh past-tense announcement of an idea the publisher's book
still has OPEN is not a report: it stays `main`'s long-standing reading, a CURRENT reduce-only close of
that idea (`EXIT_ANNOUNCEMENT`), decided by the gateway, byte for byte as with the switch off (a refused
one raises `EXIT_REFUSED` as before, not this alert).

A later CURRENT close, reduction or stop change still reaches the lot by the first rule (or the
reopening rule) and goes through every gateway check; the alert resolves once that close has flattened
the lot.

With the same key, a new OPENING on an asset and side where the bot still holds shares of an idea the
publisher stated closed is held (`SOURCE_AMBIGUITIES`, `CONFIRMED_POSITION_OF_STATED_CLOSED_IDEA`): no
second lot is placed on top of the old one. The publisher's book still records the new idea as open, so
its later exits and stop changes keep their reading; while the bot holds nothing of that new idea and
exactly one stated-closed lot on its side, an exit or stop change acts on that lot (the trade action)
and the publisher's book closes or amends its own idea (the reading). An addition to the new idea is
held (`REFERENCED_ACTIVE_IDEA_NOT_FOUND`). A past-tense report of an exit there is a report (above): it
closes the new idea in the publisher's book and sends nothing. Once both are closed a new opening trades
normally.

These two rules (holding the reopening, and routing its exits to the held lot) never act across
contracts. They count only a lot whose family has a single contract: a stock or ETF, whose recorded
contract carries no month, strike or right and whose recorded mapping terms select no month. For a lot
in a month- or strike-selected family (a future, an option family) neither applies: a reopening there
is decided as without the key (a reopening in the SAME month stacks a second lot, as on `main`), and its
exits and stop changes keep their own reading. The first rule still applies there, because it refers to
the very idea the bot holds (same contract); an exit that names another month is refused by the
existing `IDEA_CONTRACT_MISMATCH` check.

**What the operator sees.** A held reopening is a `SIGNAL_HOLD` exception for the OPEN with reasons
`SOURCE_AMBIGUITIES`, `CONFIRMED_POSITION_OF_STATED_CLOSED_IDEA`; the old lot stays in the ledger and at
the broker with its own stop. With TWO OR MORE bot-held lots of stated-closed ideas on one asset and
side, every exit and stop change there is held with `SOURCE_AMBIGUITIES`,
`MULTIPLE_CONFIRMED_POSITIONS_OF_STATED_CLOSED_IDEAS`, and, for a stock or ETF, every opening there is
held with `CONFIRMED_POSITION_OF_STATED_CLOSED_IDEA` and the same code (in a month- or strike-selected
family the reopening rule does not apply: an opening there is decided as without the key, and only the
exits and stop changes are held). Nothing the bot holds on that asset and side is reachable again until a
person resolves the lots at the broker and in the ledger; the old lots keep their old stops. This state
arises from history built with the key off (a reopening that stacked on a lot whose
close was not carried out, then a second close not carried out).

**Before turning the key on**, with the service stopped, run the read-only check on the state
directory:

```
python scripts/check_confirmed_positions.py ~/path/to/state_dir
```

It opens `runtime.sqlite3` and `execution.sqlite3` read-only and prints, per asset and side, the lots the
bot holds of ideas whose close the publisher stated (idea ids and quantities only). Exit code 1 means at
least one asset and side has two or more: resolve those first. Exit code 2: a database is missing or
unreadable.

Other effects to know before turning it on: after a recovered stop change the publisher's book keeps the
stop it read (the ledger and the broker have the new one); a partial reduction of a held reopening is
applied, as a fraction, to the old lot; and a recovered lot is exactly as exposed to a misread exit
sentence as an ordinary open lot (after a held close that was itself a misreading, such a sale moves the
bot away from the publisher, who is still long).

**Rollback.** An `EXIT_REPORTED_POSITION_STILL_HELD` alert left open when the key is turned off
says so in its text and still resolves when the ledger no longer holds its lot; no new one opens. A
rollback to a build without this alert (`8dbc3c7` or older) leaves an open alert of either kind
(`EXIT_REPORTED_POSITION_STILL_HELD`, `EXIT_REPORT_CHECK_FAILED`) open for good, even
after the lot is flat, and leaves the stored reports in the runtime store (that build loads them without
error); only a build with the alert resolves it, at its first cycle. Remove the key from the config file FIRST: a build without it (`aa7a902` or older)
refuses an unknown key and does not start. State built with the key on loads on the older build (the
stored interpreter context has the same shape); there, a reopening the rule had held is an open idea the
bot never took, so its stop changes and closes are held (`REFERENCED_ACTIVE_IDEA_NOT_FOUND`) and the old
lot stays as it is: the same exposure the older build would have reached on its own.

**AI backend.** The key has no effect when an AI structured-output backend interprets the posts: that
path runs before the rule and is unchanged.

## Failures, halt, notifications

A broker that cannot be read stops the cycle before the source is touched, so no signal is consumed
during an outage. The probe reads the account, open orders, executions, completed orders and
positions: every read the coordinator depends on. A failed sync inside recovery fails the cycle
too. Source, broker and processing failures back off exponentially, bounded by
`max_backoff_seconds` (the exponent is capped, so a long outage cannot overflow). They never move
the cursor. Unknown order outcomes are looked up again every cycle; an entry or add of unknown
outcome is never resent (see `docs/EXECUTION_CORE.md`). While the halt file exists, nothing that could add exposure is
submitted or amended, and posts are still journaled (`HALTED`). Working entry and add orders are
cancelled, and protective orders are still resized to the position. A second service on the same
state directory refuses to start: the execution store is locked.

**Alerts** (`runtime/alerts.py`): at the end of every cycle, also when the broker is down, the
service derives every state that needs a human and alerts in that cycle: an entry of unknown
outcome, an unprotected or unverified position, the broker unreadable, a reconciliation
discrepancy, a reversal, a refused exit, every other open execution exception, the halt engaged or
cleared, a revoked mapping with an open position, a roll due, repeated source or pipeline failure,
a stalled cursor, a broker identity lockout. One alert per key; notified when it opens, again every
`realert_seconds` while open, resolved when its cause is gone. Channels are registered by name
(`log`, `alerts_file`, `macos`); a new one is a module in `tradingbot/runtime/channels/` and a
config entry. `scripts/tb_watchdog.py` alerts on a stale heartbeat.

**Broker session:** a failed probe marks the session lost (`BROKER_RECONNECT_PENDING` refuses
every OPEN and ADD, protection becomes UNKNOWN). Reconnection is retried on the broker backoff and
re-runs the adapter's identity checks; a session under another account locks the service out of
the broker and engages the halt. The block lifts only after a full sync and a reconciliation with
nothing unexplained; what changed meanwhile is adopted from broker evidence and reported
(`BROKER_RECONNECTED`).

**Operator actions** (`scripts/tb_operator.py`, dashboard page *Exceptions*) are queued and applied
at the start of the next cycle; see `docs/OPERATIONS.md`. Every publisher-driven REDUCE, CLOSE or MODIFY refused because the halt is engaged sends
`HALTED_ACTION_REFUSED` naming the idea, action and order ref (identifiers and reason codes only). Post text is never stored; the journal keeps hashes, identities, reason codes and
timestamps for every stage (published, received, interpreted, gate decided, submitted,
acknowledged, filled).

## Shadow mode

`mode = "shadow"` runs the whole product (source, interpreter, mapping policy, gateway, execution
core, reconciliation, alerts, dashboard) on **real read-only quotes** with **simulated fills**.

**What it is.** The broker is `tradingbot.execution.shadow_broker.ShadowBroker`. Orders, fills,
positions, open orders, executions and the account are the strict `SimBroker`, unchanged, on a
simulated account (`SIM-SHADOW-0001`; it declares `BrokerEnvironment.SIM`). Contract resolution
(stocks and ETFs) and quotes come from ONE read-only `IbkrSession`
(`docs/IBKR_ADAPTER.md`): preflight, identity gate, Read-Only verified from TWS's own settings,
the deny-by-default outgoing allowlist. Quotes are held streams, market-data type 3 (live when
entitled, honestly labelled delayed otherwise). The simulator fills working orders against each
real quote with its existing rules.

**What it is not.** It sends no order, amendment or cancel to any broker: the only messages a
shadow run can send are the read-only adapter's (market data, contract details, account and
position reads, the config read; `tests/test_shadow_mode_sdk.py` asserts this on the wire for full
lifecycles). It does not use `tradingbot.ibkr_orders` and is not a second market-data source. It
proves nothing about broker-side order handling (acks, rejections, real fills, queue position).

**The quote mapping** (`execution/shadow_quotes.py`, pure). Quality maps one to one (anything
unknown is UNAVAILABLE). Each side's age is measured only on the adapter's monotonic clock (its
image or latest value change, never a repeat) and subtracted from a service-clock anchor, rounded
up to the microsecond; the adapter's wall stamps are never read. The anchor is never later than
any `now` a decision uses (the service sets it at each cycle start and to each post's decision
time), so the gateway measures at least the adapter's age. A side that is missing, a placeholder,
not finite or flagged off-tick, and both sides of a halted series, arrive absent; a side with
non-live ticks or an observation-time problem arrives without a time; an unreported-type LIVE
quote whose evidence has expired at the read arrives FROZEN. A property test checks that the
gateway's anchored rule refuses every quote `entry_quote_check` refuses. The quote's own
`received_at` is its OLDER side's time (the read time minus the larger side age), so the policy's
`max_quote_age_seconds` measures what the adapter measured: a hung feed that still reports LIVE
is stale (review B2). When either side's time is unknown (delayed ticks, a missing side, a halted
series, an unknown observation time), the quote the gateway and the execution core see is
UNAVAILABLE with no sides (code `SIDE_TIME_UNKNOWN`): no entry, add or exit is priced on it; the
journal keeps the adapter's own label (for example DELAYED) and reason.

**Simulated fills (review B1).** A real quote is in the simulator's store only for the instant of
one read: it is published, the simulator matches, the read's own action (a submit, amendment or
cancel) runs on it, and the store is set back to UNAVAILABLE; nothing can later match on an older
quote. An OPENING order (not reduce-only: an entry or an add) is matched only on a LIVE quote with
both sides present, bid below ask, and each side no older than the limit it was approved under
(the anchored rule's `max_quote_age_seconds` for an anchored entry, the policy's
`max_quote_age_seconds` for an explicit one). The shadow submit checks its own read first; if it
fails, the simulated broker rejects the whole bracket with a public code
(`SHADOW_OPENING_QUOTE_NOT_LIVE`, `..._SIDE_STALE`, `..._LOCKED_OR_CROSSED`, `..._LIMIT_UNKNOWN`;
journaled `SHADOW_OPENING_ORDER_REJECTED`): nothing rests. A resting opening order is cancelled
(`SHADOW_OPENING_ORDER_CANCELLED`, with the code and the quote) as soon as a read of its contract
fails that test: the simulation cannot know what a real resting order would have done on data it
does not have. This sits beside the execution core's own rules for a resting entry (it expires
once its post is older than its validity, and a publisher CLOSE or REDUCE cancels it,
docs/EXECUTION_CORE.md): whichever acts first cancels the order, the other finds nothing working,
and the journal shows one reason per order; the stop child is cancelled with its parent. The
invariant is enforced where a read is published: before a read that fails the opening test is
published, every resting opening order of the contract is cancelled in the simulator, the one
the core is cancelling in that same call included (its journal row is left to the core, and the
core's cancel then finds it cancelled, a confirmed cancel). If a cancel is refused, the read is not
published at all, the refusal is journaled (`SHADOW_OPENING_CANCEL_REFUSED`, with the code) and the
alert of the same name stays open until a later read qualifies the order, a later read cancels it,
or the order has ended. The alert is kept in memory only: after a restart it is gone, and it comes
back only if the next read that does not qualify the order is refused again. The journal row
survives the restart. Reduce-only orders (stops, closes, take-profits) keep the simulator's rules on any
real quote, and every simulated fill's label says what it was computed from:
`SIMULATED_AT_LIVE_QUOTE`, `SIMULATED_AT_DELAYED_QUOTE` or `SIMULATED_AT_FROZEN_QUOTE`.

**Streams.** One per contract, opened on demand and reused, at most the session's
`max_quote_streams` (4); at the cap the least recently read stream is closed first, but never
the stream of a contract with a working simulated order, a price condition or a position (review
S2). When every stream is held by such a contract, the new contract gets no stream: its quote is
UNAVAILABLE (`STREAM_CAP_REACHED`), its entries hold, and the alert `SHADOW_STREAM_CAP_REACHED`
stays open until a stream is free. A contract
with no stream yet does not block the loop: its stream is opened and that read returns what has
arrived (normally nothing: UNAVAILABLE, journaled `NO_STREAM_YET`), so a decision on it holds.
The approved stock and ETF families of the mapping (TLT) are opened at start and after every
reconnect, so a post normally meets a warm stream. A failed stream (request error, 1100
connectivity loss) is cancelled and reopened at once; the new subscription must earn LIVE from
its own evidence. Every unusable read is published to the simulator as UNAVAILABLE with no sides:
nothing is filled on an older quote.

**Configure and start.**

```toml
mode = "shadow"
[shadow]
paper_config = "~/.config/tradingbot/ibkr/paper.toml"   # loaded exactly as the paper check does
account = "SIM-SHADOW-0001"                             # optional; the simulated account
[execution]
expected_account = "SIM-SHADOW-0001"                    # must equal it
```

`config/runtime.shadow.example.toml` is complete (invented posts). Shadow mode refuses to start
without `[shadow] paper_config`, with a `[mock]` table (no invented market), with a historical
replay (a replay needs `compression`: decisions are taken on today's market), with any other
`expected_account`, on a state directory that mock mode used (and mock mode refuses a shadow one),
and whenever the session cannot be positively identified as the approved paper environment:
config file unsafe, profile not paper, listener absent or owned by another user, server too old,
identity mismatch, Read-Only not verified, the SDK missing, or the watched families not
streamable. Exit code 2, nothing left connected (the simulator is opened before the session, and the session is closed on any later start-up failure; review S4).

```
PYTHONPATH=src python scripts/run_service.py --config <private>/runtime.shadow.toml
```

**Start before the first post.** A post that arrives before the watched family's quote stream has
delivered its first price is blocked with `QUOTE_UNAVAILABLE` (for a mapped family, an earlier gate
such as its session window or roll window can name a different code first). The stream is opened at start and
needs a moment to deliver, so start the service before the session's first expected post, and
check the heartbeat's `shadow` block (each open stream with its label and reason) shows a usable
quote before relying on it.

**What the owner sees.** The heartbeat carries `mode = "shadow"` and a `shadow` block (quote
session state, masked paper account, requested market-data type, open streams with their label and
reason, reconnects, `fills = SIMULATED_AT_REAL_QUOTE`). The journal's `SERVICE_START` carries the
mode; every post records `SHADOW_DECISION_QUOTES` (for each quote read during its decision: label,
adapter reason, market-data type, per-side ages, problem codes); every simulated fill records
`SHADOW_SIMULATED_FILL` with its label and the quote it was computed from, journaled the moment the
fill is noted. The quote's evidence is written to the simulator's own file just before the quote
is published, so a fill that a crash left unjournaled is rebuilt at the next start from the
simulator's executions and that evidence (marked `recovered`; review S3). The Execution page shows a shadow
banner, labels positions and orders `SIMULATED at real quotes`, shows each fill's label
(`SIMULATED_AT_LIVE_QUOTE`, `..._DELAYED_...`, `..._FROZEN_...`), and lists the quotes each decision
was made on. The paper account appears only masked.

**Delayed or quiet quotes.** Anchored entries need a LIVE quote with each side changed within
`max_quote_age_seconds` (3 s for TLT). A delayed (this account's US stocks answer 2186 with delayed
ids), frozen, unreported-and-unchanging, one-sided-stale, failed or unavailable quote HOLDs or
BLOCKs the entry (`QUOTE_QUALITY_DELAYED`, `ENTRY_ANCHOR_QUOTE_NOT_LIVE`,
`ENTRY_ANCHOR_QUOTE_SIDE_STALE`, `QUOTE_UNAVAILABLE`, ...). Explicit-price entries follow the
gateway's quality rules as in mock mode. A simulated stop is checked against every real quote read,
including a delayed one, exactly as the simulator does today, and its fill is labelled
`SIMULATED_AT_DELAYED_QUOTE`; a simulated entry never fills on one.

**Session loss.** A connectivity interruption (1100) fails the streams: quotes UNAVAILABLE, entries
held, streams reopened once TWS answers again. A dropped socket, poison or disconnect marks the
broker disconnected: the existing policy applies (`BROKER_RECONNECT_PENDING`, every OPEN and ADD
refused, the broker alert, no post consumed), and `reconnect()` opens a NEW session with every
check again on the broker backoff; an identity, paper-environment or read-only failure locks the
service out and engages the halt. Clean shutdown closes every stream and disconnects
(`SHADOW_SESSION_CLOSED`).

**What remains to verify against a real TWS.** Whether TLT's live quote is entitled at all on this
account (if it stays DELAYED, every anchored entry holds, by design); how often each side changes
in a quiet session against the 3 s limit; how soon a new stream earns LIVE; whether TWS sends -1/0
placeholders before the first quote (a placeholder never counts; the current value must be valid);
how 2186 / 10090 / 10167 attach to a stream; how a TWS restart surfaces (socket close vs 1100) and
how long reconnect takes; contract resolution for TLT with `exchange = "SMART"` and no primary
exchange returning exactly one contract.

## Possibly not the publisher's own entry (candidate, default off)

`[interpreter] hold_possibly_not_own_entries = true` changes what executes unattended; it is off unless
the owner sets it. When on, an OPENING or ADDITION (a reading whose underlying action is OPEN or ADD)
whose sentence looks like it may not be the publisher's own action (a negation or instead-form at the
verb, a question, a third-party or market subject, a non-position object) keeps its reading and gets
the ambiguity `POSSIBLY_NOT_OWN_ACTION`; the gateway holds it (`SOURCE_AMBIGUITIES`). Exits, reductions
and stop changes never get the code, and a held entry never joins an atomic group: the other actions of
its sentence are grouped and executed as if the entry clause were not there (so a doubtful exit beside a
held entry can execute where the group would otherwise have held it). A held current opening does not
become an open idea in the interpreter's memory. The held action is a `SIGNAL_HOLD` exception; nothing
on `main` releases it. Code: `tkl_interpreter.py` (`POSSIBLY_NOT_OWN_ACTION`, `group_linked_actions`).

## Vocabulary review (owner only)

The entry rule fails closed: an entry holds when its post holds a word the public lists do not
know (`ENTRY_ANCHOR_POST_UNRESOLVED_MARKET`, `ENTRY_ANCHOR_CONTEXT_UNCLEAR`,
`ENTRY_ANCHOR_INSTRUMENT_UNCLEAR`, or a level whose instruction or neighbour sentence is not
understood). The journal records only the reason code and the mention kinds, and only the owner may
see the publisher's words. Dashboard page *Vocabulary Review* (`10_Vocabulary_Review.py`) shows
them to the owner, locally, as one batch of proposed lexicon additions.

**Outside reviewer (optional).** A separate, sanitized page lets ONE trusted reviewer recommend
classifications (words, kinds, counts and public codes only; no sentence, meaning or id), shown
read-only under each proposal here; the owner still decides and applies every word, and each
apply records the recommendations it was shown with. See [VOCAB_REVIEWER.md](VOCAB_REVIEWER.md).
Without its recommendations log this page is unchanged.
The wider adjudication of complete trade interpretations, which also offers this vocabulary page
as its restricted vocabulary mode, is described in [ADJUDICATION_WORKSPACE.md](ADJUDICATION_WORKSPACE.md).

**Config** (both optional; the review log is off by default):

```toml
[interpreter]
lexicon_path = "/Users/you/tradingbot-private/lexicon.json"     # the PRODUCTION private lexicon
review_log_path = "/Users/you/tradingbot-private/review.jsonl"  # the PRIVATE review log
```

With `review_log_path` set, every held action whose mapping decision is a vocabulary hold appends
one JSON line: time, post and action ids, family, the public reason code and detail, and privately
the words (with their kind: `UNKNOWN_WORD`, `PROPER_NOUN`, `MARKET_NOUN`, `INSTRUMENT_PHRASE`,
`TICKER_SHAPED`, `NEIGHBOUR_WORD`, `LEVEL_LINE_WORD`) and the sentences involved (role `LEVEL`,
`INSTRUCTION`, `NEIGHBOUR`, `PRECEDING`, `MENTION`, `LEVEL_LINE`). A neighbour sentence is logged
only when context words alone could make it a protective-levels sentence. One record per (post,
revision, action, reason code and detail): a replay or a restart that sees the same hold again
does not append it again. The review log is the ONE file holding the publisher's sentences;
proposals, candidates, the decisions file and backups hold words and public codes only. To bound
it, stop the service and run
`python -c "from tradingbot.runtime.vocab_review import truncate_review_log as t; t('<path>', 2000)"`
(keeps the last 2,000 lines). Unset, nothing is collected and every journal, alert and heartbeat
byte is as before.

**Proposals** (`tradingbot.vocab_proposal/1`, JSON lines, private). The page reads
`TRADINGBOT_VOCAB_PROPOSALS`, else `<review log>.proposals.jsonl` beside the log; without one it
builds a plain batch from the log by kind (proper noun: non-market word; market noun or instrument
phrase seen in posts of one family: a name of that family; unknown word of an instruction sentence:
instruction phrase; anything else: ambiguous). **Safer default:** a word that held a post through
the mention-with-context rule (`ENTRY_ANCHOR_POST_UNRESOLVED_MARKET`, `RULE:MENTION_WITH_CONTEXT`)
was seen next to a price or a trading word, so it may be another market: whatever its kind, it is
proposed as ambiguous (no list) and the page and the final table show, as plain text, "seen with a
price or a trading word; may be another market". The warning comes from the review log's
evidence, never from a proposals file: a file may suggest another group, but a warned word is
always pre-selected as ambiguous, and the final table repeats the warning beside the word when the
owner accepts it into a list. The warning belongs to the **word**, not to a (word, kind) pair: the
plain batch shows ONE proposal per word with all its kinds, so a warned word is never also offered,
unwarned, under another kind. "The same word" (`vocab_review.word_key`) is what the anchor rule
and the mention detector compare: case-insensitive, edge punctuation and a leading `#`, `$` or `@`
removed, a possessive `'s` removed. A phrase or compound one of whose parts (split on spaces, `/`,
`.`, `-`) is a warned word is warned too. A plural is a different word: the detector does not fold
it, so the plural in the lexicon does not remove the original's hold. The warning flag is part of
the batch digest. One line:

```json
{"schema": "tradingbot.vocab_proposal/1", "token": "zorbs", "group": "MARKET_NAME",
 "family": "TLT", "meaning": "invented nickname", "kind": "MARKET_NOUN",
 "evidence": {"posts": 4, "holds": 5},
 "categories": {"families": ["TLT"], "reasons": ["ENTRY_ANCHOR_POST_UNRESOLVED_MARKET"]},
 "measured": {"holds_resolved": 4, "executable_gained": 3, "false_executable_introduced": 0},
 "examples": [{"role": "MENTION", "text": "..."}, {"source_id": "7", "action_id": "a1"}]}
```

`group` is one of `MARKET_NAME` (market names and instrument aliases: `family_aliases[family]`),
`NON_MARKET` (non-market words mistaken for instruments: `non_market_words`), `INSTRUCTION_PHRASE`
(publisher-specific instruction phrases: `context_words`) or `AMBIGUOUS` (no list until the owner
picks one). `family` must be a family code. `measured` holds public counts only, from a local
evaluation, and the page labels them "claimed by the proposals file; not verified by this page";
anything else, or `null`, is shown as "not measured". An example should be a reference into the
review log (`{"source_id", "action_id"}`), resolved when the page renders; inline `text` is
displayed but never copied into another file. A plain batch built from the log emits references
only. At most five example sentences are loaded per proposal. Words already in the lexicon or kept
holding are not proposed again.

**The batch.** For each proposal the owner edits the meaning, may change the group (and family), and
chooses accept, reject (not now), keep holding (recorded, not offered again) or leaves it undecided.
The page shows a **final table** of the batch (each word, the exact list it is written to and its
family, and its effect: "removes a hold: posts containing this word may become executable" or
"keeps holding") with a **digest** of the table and of the production lexicon's bytes; the
confirmation names that digest. *Apply batch* recomputes the batch from the current files at click
time and refuses when the digest differs ("the batch changed since you reviewed it"). Widgets are
keyed by a stable id of each proposal (word, kind, group, family), never by position, and every
verdict and confirmation is cleared after any write (apply, undo, candidate). *Undo* and *Write a
candidate* need their own confirmation.

*Apply batch* is one change of the production lexicon: each accepted word is checked by the
service's own loader (`service.load_lexicons`; a refused word is listed with the loader's reason and
left out), the whole result is checked again, then written atomically (temporary file and rename),
mode 0600, with one timestamped backup beside it (`lexicon.json.bak-<UTC time>`). *Undo* restores the
latest backup and drops that batch's records; it refuses when the lexicon is not the file the tool
last wrote (its sha256 is recorded per write), so a hand edit is never silently discarded: the
message names the backup to restore by hand. Only the `entry_anchor` lists change; every other
key, including the interpreter's own sections, keeps its content and meaning, but the file is
re-serialised (JSON, two-space indent), so its formatting may change. Keep-holding words, the
applied words, the owner's meanings and the sha256 of each write are kept in
`<lexicon>.review-decisions.json` beside the lexicon; a keep-holding word that could not be
recorded is reported as failed. **A new word
takes effect only when the service (or a replay) is restarted.**

**Experiment versus production.** *Write a candidate* writes the production lexicon plus the accepted
proposals, validated by the same loader, to a separate file (`<lexicon>.candidate.json`) marked
`candidate_lexicon`; the production lexicon is only read. A candidate is only ever written to a
`*.candidate.json` path, never over a file without the marker, the production lexicon, a backup,
the decisions file or the review log. The service refuses to start with a
candidate as its `lexicon_path`; only an offline replay may load one, explicitly:
`scripts/run_service.py --config <replay.toml> --source replay:<posts.jsonl>
--allow-candidate-lexicon` (refused with any live source, and in shadow mode whatever the source). The candidate replay needs a **new
state directory** (no heartbeat, no journaled event or signal) or one an earlier candidate run
marked (`CANDIDATE_RUN`); it marks it, and a production run on a marked directory is refused, so
experimental holds and trades never enter production's journal. Production eligibility therefore
changes only through *Apply batch* (or the owner editing the file by hand).

**Privacy rules.** Every private file (review log, proposals, lexicon, backups, decisions,
candidate) lies outside **this program's repository** (the checkout it runs from, its main
checkout and every linked worktree of it, compared by their common git directory), outside any
`.git` directory and outside any bare repository; the service refuses to start otherwise, and
refuses a group- or world-readable review log. "Inside" is decided by **file identity** (device
and inode of every existing enclosing directory, compared with this program's checkout, its main
checkout, every linked worktree recorded in the common git directory and the git directory
itself), never by comparing strings, so a case or Unicode-normalisation variant of a directory
name or a symlinked parent cannot pass on a file system that folds them (macOS does); string checks
remain as an extra refusal, and any error while checking refuses. A repository nested inside
this program's main checkout is therefore refused too, also when the service runs from a linked
worktree. When this program's repository cannot be determined (an installed package, no git
checkout, a git directory that does not exist), every git work tree is refused (fail closed); so is
another work tree whose own git directory cannot be found. After start nothing is trusted either:
every private write (review log appends, lexicon, backups, decisions, candidate) opens its file
relative to a held descriptor of its checked folder, never through a link (`O_NOFOLLOW`), re-runs
the path check and requires the folder to be the same directory (device and inode) before and
after opening, and refuses a file whose link count is above 1 (a hard link elsewhere, checked with
`fstat` on the open file). A refused review-log append raises `REVIEW_LOG_WRITE_FAILED` by code
only; the service and the hold are unaffected.
A path inside **any other** git work tree is allowed (the Product Owner's decision: the owner's
workspace is itself a private repository) and warned: a banner on the page saying the file could
be committed to that repository by mistake and that the tool cannot prevent it, and, when the
review log is on, a start-up alert `PRIVATE_PATH_IN_OTHER_GIT_TREE <file> OTHER_GIT_WORK_TREE`
(no path). A work tree whose git directory lives elsewhere without a `.git` entry
(`core.worktree`) cannot be detected. A cloud-synced folder (`~/Library/CloudStorage`,
iCloud Drive, `~/Dropbox`, OneDrive, Google Drive, possibly iCloud Desktop and Documents) is
allowed by the owner's policy but warned: a banner on the page and, when the review log is on, a
start-up alert `PRIVATE_PATH_IN_SYNCED_FOLDER` naming the file kind and path class only. A
non-synced private directory is recommended for the review log, proposals, candidates and
backups; credentials never belong in a synced folder. A path can carry both warnings.

Recommended layout: one private folder, mode 0700, outside this program's repository, ideally not
synced and not in any git work tree, holding all of the owner's review files:

```
~/tradingbot-private/            (chmod 700)
  lexicon.json                   [interpreter] lexicon_path (chmod 600)
  lexicon.json.bak-<UTC time>    backups, one per applied batch
  lexicon.review-decisions.json  keep-holding words, applied words, meanings, write hashes
  lexicon.candidate.json         a candidate for an offline replay only
  review.jsonl                   [interpreter] review_log_path (the only file with sentences)
  review.proposals.jsonl         proposals (optional)
```

A lexicon the loader refuses stops the
service with a `ConfigError` naming the error type, field paths and count only, never a value. Files are created with mode 0600. The
private words ride on the mapping decision as a pydantic private attribute that no serialisation
reads, so they never reach the journal, logs, alerts, the heartbeat, the exception register or
another page. (`pickle`, `copy.deepcopy`, `model_copy` and `==` on a decision do carry or compare
the private evidence; nothing under `src/` does any of these to a decision, and a test scans for
it.) A failed write raises `REVIEW_LOG_WRITE_FAILED` by code only and never stops the service. The
page refuses to run unless Streamlit is bound to localhost with usage statistics off, renders every
private or file-supplied string as plain text (never Markdown, HTML, links or images), keeps no
sentence in its session state, caches nothing and puts nothing in the URL. Binding to localhost
does not protect against other user accounts on the same Mac:

```
PYTHONPATH=src streamlit run dashboard/app.py --server.address 127.0.0.1 --browser.gatherUsageStats false
```

**The honest limit.** The owner's judgement is the safeguard. A word wrongly marked "not a market"
or added as a family name removes a hold that protected against a second market; a word wrongly
added as instruction wording widens what an anchor sentence may say. Nothing is accepted
automatically, and no validator is relaxed: the loader still refuses a disqualifying word, a market
noun as a non-market word and a marker word in an alias.
