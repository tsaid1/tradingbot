# Runtime service (mock, shadow and paper modes)

`src/tradingbot/runtime/` runs the pipeline as one restart-safe service:

```
source -> TklInterpreter -> mapping policy -> BrokerEventReplay.process -> SimBroker -> reconcile
          (+ private      (HOLD anything      (recover, gate_source,                    heartbeat,
           lexicon)        not DIRECT)          gate_action, coordinator)                 dashboard
```

Three modes are accepted. In two of them every order, fill, position and the account are simulated
by the strict `SimBroker`: `mode = "mock"` (a static invented market) and `mode = "shadow"` (real
read-only IBKR paper quotes, see "Shadow mode" below); neither has any route to an order-capable
broker. The third, `mode = "paper"`, runs the same service on ONE named paper experiment's
order-capable binding (`paper-runtime-1`); it is NOT authorized to run: the owner approves each
session (see "Paper mode" below). When the private order config names `paper-portfolio-1` instead,
mode "paper" runs the paper PORTFOLIO session (see "Paper portfolio mode" at the end; NOT authorized
either).

## Run it

```
PYTHONPATH=src python scripts/run_service.py --config ~/.config/tradingbot/runtime.toml
PYTHONPATH=src python scripts/run_service.py --config runtime.toml --once  # refused in paper mode
PYTHONPATH=src python scripts/run_service.py --config runtime.toml --source replay:posts.jsonl
PYTHONPATH=src python scripts/run_mock_service_demo.py      # invented posts, kill + restart
PYTHONPATH=src python scripts/run_service.py --config <paper runtime config>  # paper: NOT authorized
PYTHONPATH=src streamlit run dashboard/app.py                # page "Execution"
```

Exit codes: 0 clean stop, 2 config refused, 1 unhandled fault. The dashboard reads the config named
by `TRADINGBOT_RUNTIME_CONFIG` (default `~/.config/tradingbot/runtime.toml`).

## Config

One TOML file; `config/runtime.example.toml` documents every key. Unknown keys, a missing required
table (`paths`, `source`, `service`, `policy`, `execution`) or any mode other than `mock`, `shadow`
or `paper` refuse to start. **The config fails closed (review F4):** every size, cap, collar, freshness and timing value
the service uses must be written out, or the service refuses to start and names each missing key
(`config.REQUIRED_KEYS`). Nothing that sizes or bounds an order runs on a default. Paper mode is the
deliberate exception, the owner's to accept: it takes no `[risk]` table, its exit mode is a code
constant, and the experiment's caps (code constants) bound every order it sends (see "Paper
mode"). Relative paths resolve against the config file.

* `[paths]`: `state_dir` (runtime, execution, replay and SimBroker SQLite files, `heartbeat.json`,
  `notifications.log`), `halt_file`, `mapping_file`.
* `[source]`: `kind = "replay"` (`file`, optional `compression` (never in paper mode), `lag_seconds`,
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
* `[paper]` (paper mode only, and required there): `order_config`, the private order config that
  names the one experiment, and optional `instructions` (`"live"`, the default, or `"operator"`:
  the one kind of instruction line the session acts on); see "Paper mode".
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
`DeliveryFileSource` (`[source] format = "sp500_delivery"`, paper mode only) is a replay-file
source that follows the private delivery file of the S&P 500 record's collector (paper mode,
below).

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
state directory refuses to start: the execution store is locked. Paper mode has a HALT of its own,
stronger than the halt file: no cycle acts at all (see "Paper mode").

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
the broker and engages the halt (paper mode keeps one exception, the securing of its exits: see
"Paper mode", the identity lockout). The block lifts only after a full sync and a reconciliation with
nothing unexplained; what changed meanwhile is adopted from broker evidence and reported
(`BROKER_RECONNECTED`).

**Operator actions** (`scripts/tb_operator.py`, dashboard page *Exceptions*) are queued and applied
at the start of the next cycle; see `docs/OPERATIONS.md`. The tool refuses a paper config and any
state directory a paper session used. Every publisher-driven REDUCE, CLOSE or MODIFY refused because the halt is engaged sends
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

## Paper mode (`paper-runtime-1`; NOT authorized to run)

`mode = "paper"` runs the same service (source, interpreter, mapping policy, gateway, execution
core, reconciliation, alerts) on ONE named paper experiment's ORDER-CAPABLE binding: the
experiment `paper-runtime-1` (`caps.PAPER_RUNTIME_1`, docs/IBKR_PAPER_ORDERS.md). Its orders go to
the paper account. Nothing here may run before the owner has merged it and approved the named
session (the runbook at the end of this section). Code: `runtime/paper.py` (the assembly, the
locks, the reconciliation rule) and `ibkr_orders/runtime_binding.py` (`IndexExitPaperBroker`).

**What it trades.** Every rule of the staged experiment: one share of SPY at most, long only, a
limit entry at the ask, and two exits that are market sales released by the broker when the index
crosses their levels, held as one one-cancels-all pair. The setup is the committed paper mapping
(`runtime.paper.MAPPING_FILE`), loaded only by its digest (`runtime.paper.MAPPING_SHA256`). It is
the setup the owner approved for the index, with one share; an explicit entry price is held.

**The locks.** The `[paper]` table is accepted only with `mode = "paper"`, and paper mode requires
it. The private order config can only name the experiment, and paper mode accepts only
`paper-runtime-1` or `paper-portfolio-1` (checked before the broker SDK is imported, by the binding
and by the service; the portfolio: "Paper portfolio mode", below); the collector's delivery file
(`format = "sp500_delivery"`) is the source of `paper-runtime-1` only.
Paper mode refuses a what-if mapping, a candidate lexicon, any source but a local replay file (and
in it any line not of the session's one kind: the provenance lock, below), and any broker but this
binding;
every other mode refuses this binding, any order-capable paper
binding and any broker that declares PAPER or LIVE. There is no second way to the wire, and the
order session treats the three kinds of request differently:

- **A placement** (`PaperOrderSession.place`: the entry and its two exits, a close) is judged by
  the guard, the whole bracket before any frame; then, at each frame: the guard's re-check
  immediately before it, the binding's last word (`pre_send_check`: the HALT, one opening per
  journal, the reconciliation rule's block, the opening's send deadline), the submission journal
  (the frame counted and written durably before it leaves) and a one-shot permit for exactly that
  frame.
- **An amendment** (`modify_condition`: an exit's level; `modify`: a limit, stop or quantity of a
  working order) is the same: the guard, its re-check, the binding's last word, the journal (it
  counts), its one-shot permit.
- **A cancel** (`PaperOrderSession.cancel`) takes another path: it needs a READY session
  (connected, its identity gate passed) and an own, non-final order of this client, and it leaves
  with its own one-shot cancel permit. It is never judged by the guard, never asked of the
  binding's last word, never journaled and never counted, so the submission cap never refuses it.
  The binding adds its own conditions before a cancel the core asks for: none while HALTED, and a
  protective exit only after the exit dry check. The binding's own cancels (a sold exit's sibling,
  an entry at its deadline, the narrow retry while halted) go straight to
  `PaperOrderSession.cancel`.

**Config.**

```toml
mode = "paper"
[paper]
order_config = "~/.config/tradingbot/ibkr/paper_orders.toml"  # private; orders = "paper-runtime-1"
# instructions = "operator"   # lines the owner writes himself (below); the default is "live"
[source]
kind = "replay"
file = "<private folder>/session-posts.jsonl"                  # the owner's own file, mode 0600
# or the collector's handoff (DECIDED 76, 78), instead of the owner's own file:
# file = "<the collector's private root>/delivery.jsonl"
# format = "sp500_delivery"
# expected_author_id = "<the publisher's numeric id>"
# rehearsal = false   # true only for a rehearsal on a collector in test mode (invented posts)
[execution]
expected_account = "<the paper account>"
```

There is no `[mock]`, `[shadow]` or `[risk]` table, and the replay source takes no `compression`
(refused at start, `PAPER_SOURCE_COMPRESSION_REFUSED`): a compressed replay rebases every line
onto the service clock from the first one read, so a line written while the service was not
reading would look just written and pass the signal-age rule. The missing `[risk]` table is a deliberate
exception to the fail-closed rule (F4), the owner's to accept: the risk gates measure an anchored
stop from the stated level while the paper mapping measures it from the live index, so until the
two agree the gates run their fixed cash baseline (the `RISK_GATES` journal line: a long cash ETF
position passes, no account value is read) and the experiment's caps bound every order. Paper mode
needs a state directory of its own: it refuses one that another mode used (or that shadow mode
marked), and every other mode refuses one it used. Keep it, the order config's own state
directory and the replay file outside the checkout: a file inside it makes the build unclean.

**The replay file** is the instruction source, so it is held to the order config's rule: the
user's own regular file, no symlink, not readable by others (0600). It is refused at start before
any session opens, and at every poll a file that is not private is not read (the source fails and
backs off; nothing is decided).

**The provenance lock** (the owner's decisions of 2 December 2026, DECIDED 82 and 91). A paper
session acts on ONE kind of line, the kind its config declares (`[paper] instructions`). A live
session (the default) acts only on a line written live: a line whose `provenance` is not
`LIVE_API_USER_CONTEXT` is refused before anything acts on it (`PAPER_REPLAY_LINE_NOT_LIVE`,
journaled and alerted at once, by its identifiers and its provenance, never its text). An operator
session acts only on an `OPERATOR_AUTHORED` line written by the one writer (below); any other
line, a live one included, is refused the same way (`PAPER_OPERATOR_LINE_REFUSED`, its reason
`PAPER_REPLAY_LINE_NOT_OPERATOR` and the provenance). A refused line is consumed and never read
again. It is not interpreted, mapped, gated, decided or sent, no quote is read for it, and it
never enters the book: the lines that follow are read against the book exactly as the admitted
lines made it. Without the lock such a line would be decided as history (as of its own
publication, every quote read stamped no later than that), outside the signal-age rule. A state
directory serves one kind: a live session refuses a directory an operator session used, and the
reverse. Mock and shadow modes have no such lock.

**Operator-authored instructions** (`[paper] instructions = "operator"`; the owner's DECIDED 89 and
91; `runtime/operator_lines.py`, `scripts/paper_operator_line.py`). The owner writes each
instruction himself, for the session, and the session acts on it as execution evidence, never as
evidence of what the publisher said. Timeline spend stays at $0: nothing is read from X.

- *Identity.* Every line carries `provenance = "OPERATOR_AUTHORED"`, a value of its own: not paid
  content, not live. Its author is `OPERATOR` (never a publisher's numeric X id), so an operator
  line never claims the publisher's identity or a verified publisher post. Its `verified_author`
  is true because the gateway acts on no line without it; on an operator line that value is
  asserted by the line itself (the writer writes it) and protected only by the file's permissions
  (0600, the owner's user): nothing outside the line verifies it (for an X source, by contrast,
  the adapter sets it from the session and the pinned endpoint). The lock checks only that a line
  asserts it together with the author `OPERATOR`.
- *The one writer.* `scripts/paper_operator_line.py --config <paper runtime config> '<text>'`
  takes the instruction and NO time. It stamps `published_at` and `received_at` from the machine
  clock in UTC at the moment it writes, and appends exactly one line, in one `O_APPEND` write
  (then `fsync`), to the session's replay file (the config's `[source] file`, private, 0600). Each
  line carries the file's id, a sequence number and the SHA-256 of the line before it, so the file
  is a hash chain. The writer holds an exclusive lock while it reads and appends (two writers at
  once are serialised, each chaining to the other's line). It refuses (nothing written) a config
  that is not an operator session's, a file that is not the user's own 0600 file, a file whose
  chain is broken or whose last line is incomplete, an empty instruction, and a machine clock that
  reads earlier than the last line's stamp (the clock stepped back: write again once it has
  passed). `--new-file` keeps the current file as evidence (renamed `<file>.<UTC time>.kept`
  beside it, untouched) and starts a new private one.
- *The writer's guards* (brief OPW; the runtime reviewer's round 5, (d) and (e4), and the
  merges' review, section 3). Each is the writer's: the reader and the decision path do not
  look at them.
  - A REPEATED INSTRUCTION is refused: a text identical to an earlier instruction of the same
    file (the instruction's text as the chain records it, compared exactly), naming that line's
    number and stamp, nothing written. An instruction written twice is acted on twice wherever
    the session's rules allow it: a reduction reduces again, and an opening written again after
    its idea closed opens a new idea (on `paper-runtime-1`, one opening per journal absorbed
    that; on the portfolio it would not). `--again` writes it when it is meant; the service
    then acts on it again, and the journal labels it (`PAPER_OPERATOR_REPEATED_INSTRUCTION`:
    its line and `repeat_of`, the latest earlier line with that text, never the text: the same
    text as line N, not that line N acted, which the lock may have refused; once per line,
    whoever wrote it, nothing else changed). With no text
    argument the writer reads the instruction from standard input (a prompt), so that it never
    enters the shell's history and no recalled command can write it again.
  - `--new-file` NEVER LOSES A LINE SILENTLY. Under the writer's lock it counts the lines of the
    current file that the session's runtime store does not show as read, and refuses while there
    are any, naming them (as before: wait one cycle). With `--force` it starts the new file
    anyway, and those lines are never read: the writer prints their numbers, and the new file's
    first line, its FIRST RECORD (not an instruction), keeps the old file's id, its last line and
    those numbers, or "unknown" when no runtime store exists to say what was read. The owner
    acknowledges them with `--acknowledge-unread` (an acknowledgment record in the chain).
  - NOT ITS OWN FILE: the writer writes only into its own chain. A file at the config's path that
    it did not start (empty: every file it starts holds its first record; or a first line that is
    not the writer's, the S&P 500 collector's delivery file for one) is refused for an
    instruction, the acknowledgment and `--new-file` alike, nothing written or changed; only
    `--new-file --force` moves such a file aside, untouched, and starts the writer's own. A file
    the writer wrote before first records existed (its first line an instruction) is its own.
- *At read* (the session's source, `OperatorLineSource`). Only complete lines are read: a line
  still being written is waited for, never refused and never acted on. The chain is verified from
  the first line at every poll, and the line before the cursor must still be the line read there
  (its SHA-256 is kept with the cursor), so a line edited, inserted, reordered or removed, after a
  later line was written or after the service read it, a restart included, breaks the chain. That
  line and every later line of the file are refused, journaled and alerted
  (`PAPER_OPERATOR_CHAIN_BROKEN`, once, at the poll that finds it; `PAPER_OPERATOR_LINE_REFUSED`
  for each line), until a new file: the break is kept, so a file put back by hand stays refused.
  Also refused, each alone: a line whose two times differ, a revision other than 1, an author that
  is not `OPERATOR`, a line stamped before the line before it. A new file is another file at the
  path (another inode: `--new-file` moves the old one aside) whose first line is not the first
  line read so far; it is read from its first line and journaled (`PAPER_OPERATOR_NEW_FILE`);
  while it is still empty, nothing is read and nothing is broken. The same file emptied or cut
  short in place is a break ("lines were removed"): only `--new-file` starts a new file. The two
  records (the first record, the acknowledgment) are never handed on as instructions; one not as
  the writer writes it (a first record anywhere but line 1, a field of its own, a second
  acknowledgment, an acknowledgment of other lines) breaks the chain at its line. The new-file
  notice carries the first record's last line and unread lines. A file whose first record names
  unread lines (or says their reading is unknown), not acknowledged before any break, is
  journaled (`PAPER_OPERATOR_LINES_NEVER_READ`: their numbers, never their text) every time
  the service opens it, at each start and at the switch to it, and alerted as ONE open alert
  for that file: notified at each opening, repeated on the session's schedule, resolved when
  the acknowledgment is read (`PAPER_OPERATOR_UNREAD_ACKNOWLEDGED`, journaled once). A file
  without records reads as before.
- *The 90 seconds.* An admitted operator line is decided as a live line is: at the clock's now
  when it is read, never as history, and never if stamped before the service's first start. The
  gateway's signal-age rule (-5 s to +90 s) counts from its stamp, and the opening's send deadline
  has the stamp plus 90 s as one of its terms; every other check, the close fix and the
  compression lock are unchanged. A line read more than 90 s after it was written (written while
  the service was stopped, for example) or stamped in the future is blocked
  (`SOURCE_STALE_OR_FUTURE`) before anything is sent.
- *Kept apart.* The session's start record (`PAPER_SESSION_INPUTS`, which the start message
  prints, and `SERVICE_START`) carries `instructions = "operator"` and "operator-authored:
  execution evidence, not publisher evidence"; so does the lifecycle view (the Execution page).
  Every decision row carries `provenance = OPERATOR_AUTHORED`. An operator session takes no
  `[interpreter] review_log_path` (`PAPER_OPERATOR_REVIEW_LOG_REFUSED`: its lines are never the
  publisher's vocabulary), and the coverage report (the families the publisher names) skips its
  rows.
- *What the chain proves, and what it does not.* It proves the order and integrity of lines once
  their hash is fixed: a line edited, inserted, reordered or removed after a later line was
  written over it, or after the service's cursor passed it, breaks the chain. It does NOT prove
  who wrote a line. Anything running as the owner's user (the file is his, mode 0600) can append
  a line in the writer's format, with any stamp it chooses, or rewrite every line the service has
  not yet read; such a line passes the chain and the lock and is acted on as the owner's. Hence
  the session's precondition: nothing but the owner's writer writes the file (the runbook).

**The collector's delivery file as the replay file** (`format = "sp500_delivery"`,
`runtime.sources.DeliveryFileSource`; the owner's decisions above the config). The S&P 500
record's collector
(`eval_tools/sp500/collect.py`, outside this repository) is the ONE reader of the publisher's
timeline, under the owner's allowance for paid reads. It writes each delivered post version once
to its private delivery file, the input of the owner's sealed review. Paper mode may follow that
file instead of the owner's own replay file:

- Who writes it: the collector, never the owner and never the runtime. The runtime makes no
  request of any kind; it reads that one file, never the review's record or any other file of the
  collector's private root, and writes nothing there.
- What the runtime takes: only `POST` lines are posts; the collector's event lines
  (`START_POINT`, `START`, `STOP`, `GAP`, `GAP_END`) are never posts (below); an unterminated last
  line is a write in progress and is read once complete; a version whose post id is already on an
  earlier line with the same content (its receipt time aside) is skipped (the collector's own
  rule), also across a restart of either side, while one with OTHER content stops the source at
  the later line (`SAME_ID_OTHER_CONTENT`: two contents under one id mean one is not what X served);
  any other line stops the source (below).
- A bad line (not UTF-8, not JSON, nested too deep, not an object, an unknown kind, a missing or
  invalid field, a check that is not a boolean, a line longer than 256 KiB; a post whose text is
  longer than the post model's 20,000 characters, which the message says in those words beside its
  code `INVALID_FIELD:text`, X allowing longer posts): the valid posts before
  it are handed out first, then the source STOPS at that line, with the same plain-words alert and
  journal as a replaced file (below). The message names the line and its code, never its content;
  for an unknown kind it says the collector may have been updated (this runtime then needs the
  same update). Nothing at or after the line is read. The remedy is the HALT and the end of the
  session; the collector's file is left exactly as it is (it is the sealed review's input and the
  collector's own record: no message of the runtime tells the owner to change it). Every exception while
  reading is this source's own error, never the cycle's (`UNEXPECTED:<type>` when it is not a
  line's). A file larger than 16 MiB is not read at all (`FILE_TOO_LARGE`).
- What travels unchanged: the version's post id, the root's source id, the revision, the
  publication time (the original one, also for an edit), the edit time and the collector's
  receipt time, which the journal keeps as its own value. The author is the collector's check.
- The times against the post ids' own. An X post id carries the moment X created that version:
  a first revision's id is checked against its publication, an edit's root id against its
  publication and its own id against its edit time. A difference beyond 2 s
  (`DELIVERY_ID_TIME_TOLERANCE_SECONDS`, proposed; the owner's number) stops the source at that
  line like any bad line (`ID_TIME_MISMATCH:<which id>:<difference>`, `EDIT_WITHOUT_REVISED_AT`,
  `ID_NOT_A_SNOWFLAKE:<which id>`): a collector defect writing its receipt or an edit's time as
  the publication would otherwise make a late post look fresh. X's own `created_at` is the id's
  time cut to the second, so an honest line differs by under 1 s; a re-dated post can look at most
  2 s younger than it is.
- The collector's three checks, `author_verified`, `text_complete` and `is_repost`, must each be
  JSON `true` or `false`. Anything else (a missing key, `null`, `1`, `"true"`) is not the
  collector's word and stops the source, as a malformed line does. The gateway then blocks an
  unverified post, holds a cut-off one and never trades a repost (`REPOST_NOT_AUTHOR_INSTRUCTION`).
- Every post is LIVE (`LIVE_API_USER_CONTEXT`): decided at the runtime's clock, with the signal-age
  rule and the opening's send deadline counted from the post's publication, never from the
  collector's receipt. A post read too late is retained and refused as stale
  (`SOURCE_STALE_OR_FUTURE`), never sent late. The source sets that provenance itself (a line
  carries none, and anything a line names is ignored), so the provenance lock above never refuses
  a delivered post. Nothing rebases or re-dates a delivered post: no compression (paper mode
  refuses it, `PAPER_SOURCE_COMPRESSION_REFUSED`).
- An edit is its own entry, as the collector writes it; the gateway holds it
  (`SOURCE_EDIT_REQUIRES_REVIEW`), as it holds any edited post.
- The replay file's rules hold unchanged: the owner-only rule at start and at every poll, its
  digest at start, `kind = "replay"`. Every other mode refuses this format.
- A file shortened, rotated or replaced. With each committed post the source keeps, in its own
  state, the bytes consumed so far (their length and SHA-256). At every poll, before anything is
  read, the file must still begin with exactly those bytes. Otherwise (`FILE_SHRUNK`,
  `FILE_REWRITTEN`, or a state that records lines read without their bytes,
  `STATE_WITHOUT_PREFIX`) the source STOPS: nothing more is read, the owner is alerted at once in
  plain words (`DELIVERY_SOURCE_STOPPED`, open while the stop lasts, then on the usual re-alert
  schedule) and the stop is journaled once (`DELIVERY_SOURCE_STOPPED`; `DELIVERY_SOURCE_RESUMED`
  when the original file is put back). Only the content counts: the same bytes under a new inode
  are the same file. When reading resumes after any stop, the owner is told ONCE
  (`DELIVERY_SOURCE_RESUMED`, "the runtime reads posts again"): the line reading resumed at, and
  that the posts read now may be decided late (one read beyond the signal-age limit after its
  publication is refused as stale, a publisher close included).
- The collector's own lines. Each event line is journaled once (`DELIVERY_COLLECTOR_EVENT`: its
  line number, kind, codes and times; a value that is not a code is replaced, never copied), and
  the collector's state they show is alerted in plain words while it lasts: STOPPED
  (`DELIVERY_COLLECTOR_STOPPED`: a `STOP` after its last `START`, or no `START` at all; a stopped
  collector is not "no posts"), its READS FAILING (`DELIVERY_COLLECTOR_GAP`: a `GAP` not yet
  followed by a `GAP_END`; posts then arrive late and are refused as stale), or a run in TEST MODE
  (`DELIVERY_COLLECTOR_TEST_MODE`: a `START` with `test = true`; its posts are invented). The
  source keeps reading meanwhile, with one exception: a session on the publisher's own posts never
  acts on an invented one. The posts of the CURRENT run while it is in test mode STOP the source at
  the first of them (`COLLECTOR_TEST_MODE_POST`); the posts of a test-mode run that has ENDED (a
  later `START` has `test = false`), wherever they lie in the file, are read past: never handed to
  the runtime's decisions whatever time they carry, journaled once each
  (`DELIVERY_POST_READ_PAST`, code `TEST_MODE_RUN_ENDED`) and told once. Both hold unless the
  session is marked a rehearsal (`[source] rehearsal = true`, false by default,
  accepted with this format only; the session inputs record `delivery_rehearsal` and the start
  message adds a `REHEARSAL` line). A `START` whose `test` is not a real boolean stops the source
  as a bad line (`NOT_A_BOOLEAN:test`). A collector that dies
  without writing its `STOP` (a crash, a kill, the machine asleep) still looks like a quiet
  publisher: the file carries no heartbeat of the collector.

**The build record.** Before any order session is built, `runtime.paper.build_broker` runs the
adapter's check (`scripts/ibkr_paper_build_record.py`, `check_record`) on this checkout's record in
the experiment's OWN evidence directory, `<order state_dir>/ibkr_paper_orders/paper-runtime-1.evidence/build-<commit>.json`.
No record, another commit or tree, a dirty checkout (an ignored file under `src` or `scripts`
included), another Python, broker SDK or `tradingbot`, or a suite that did not complete between
the previous session's close and today's open: refused (`BUILD REFUSED`), nothing connected. A
record of `paper-test-3` never serves. The service writes no bytecode (`scripts/run_service.py`
sets `sys.dont_write_bytecode`).

**What the session's approval names.** At start the runtime records `PAPER_SESSION_INPUTS` (the
journal, the store, and the start message of `run_service.py`): the SHA-256 of the runtime config
as it was read and parsed, of the lexicon as parsed, of the replay file as it is at start, and of
the committed mapping; for an operator session also `instructions = "operator"` and the statement
"operator-authored: execution evidence, not publisher evidence" (a live session's inputs are as
before: they name no kind, and its config's digest pins it).

**Exit mode.** The bounded one of the paper experiments (`runtime.paper.EXECUTION_OVERRIDES`): the
protective exits are DAY orders (they lapse at the close, so a share still held then is unprotected
overnight); a close is a SELL limit at the fresh bid; a close still working after its validity is
cancelled and confirmed, never resent.

**Protection comes from the broker's echo.** An exit is handed to the execution core with its
condition only when the broker listed it in this read, its latest open-order echo is exactly what
was sent (the order's side, type, quantity and parent; the condition; both flags; the group and
its type), and the pair's other exit is listed, echoed exactly too, and PreSubmitted or Submitted.
An Inactive, PendingCancel or PendingSubmit exit protects nothing. Otherwise the core reports the
share unprotected (`UNPROTECTED_POSITION`), exactly as for any position. What was sent survives a
restart in `paper_sent_orders.json` (state directory, no account in it, written durably); without
it the share is reported unprotected, and an unreadable record refuses the start. A record that
cannot be written is alerted (`PAPER_SENT_RECORD_NOT_WRITTEN`: after a restart the exits it lacks
would be reported unprotected and their sibling not secured by the product) and written again at
the binding's looks; the alert stays open, also across a restart, until this process has written
it or no order of the experiment works at the broker.

**The sibling exit.** Once either exit of the pair has reported any fill, the other is a market sale
that would open a short if it fired. The broker must cancel it within `SIBLING_WAIT_SECONDS` of the
fill's receipt; otherwise the binding cancels it; either way a read must then show it gone from the
open orders and Cancelled in the completed orders (`PAPER_SIBLING_SECURED`). Every call of the
binding looks at the exits first, and between two cycles the runtime looks every
`WATCH_SECONDS`. So the product notices a fill at its next look: between cycles within
`WATCH_SECONDS`; during a cycle within the longest stretch of that cycle without a call of the
binding, which includes the cycle's work that is not the binding's (the stores, an alert's
delivery: the `macos` channel waits up to five seconds for its notification; no network channel
ships). The broker is given `SIBLING_WAIT_SECONDS` from the fill's receipt, so the product's cancel
leaves at the later of that and the next look. On the fake, over a session's cycles (an opening, a
stop change, a close), the longest stretch between two looks was about 2.0 s with the session's
production stream timings (an index read's window) and about 1.0 s with the tests' timings. When the cancel cannot be confirmed, or both exits sold, or the sold exit's
group is not exactly the two exits as sent (a sibling missing from the record, or a third member:
nothing is ever secured vacuously), the runtime HALTS (below).

**The cancels of a publisher close.** The core cancels the stop first; the binding cancels the
pair's target first and confirms it, and only then dry-checks and cancels the stop. A target not
confirmed cancelled leaves the stop untouched; the stop's cancel failing after the target's leaves
the share with its stop. A cancel is never refused by the submission cap. What the cap does refuse
once it is used up is the closing limit itself, so the exit dry check then keeps both exits.

**Timing.** The index's age is measured at the read's own observation (its snapshot's time less
the last's exchange time), as the execution quote's sides are. The index is read at most once per
reference time, through a short window (`INDEX_STREAM_SECONDS`): the runtime sets a reference time
at the start of each cycle and again for each post's decision, so each post's decision makes one
index read, and a later read in the same cycle (its reconciliation) is answered from the last
decision's read. An opening has a send-time
deadline: the earliest of the post's publication plus its signal-age limit, the index value's own
time plus its age limit, and the execution quote's older side plus its age limit. The binding checks
it before the order session and again before each frame; past it, nothing is sent. An amendment
of the opening (the core never re-prices an entry today) is checked at its frame against the same
deadline; past it, or with none known, nothing is sent. An entry still
unfilled at that deadline is cancelled and confirmed (`PAPER_ENTRY_CANCELLED_AT_DEADLINE`), by the
binding at its next call or between cycles; the deadline is kept for a restart
(`paper_entry_deadlines.json`). Without that rule the core cancels a working entry at its first
cycle after the publication plus its validity; that rule stays as the backstop.

**The close fix** (the owner's decision of 2 December 2026). Every read of a decision is stamped
no later than the decision's reference time, and the core judges an exit's quote against the
clock after its read; with the session's production stream timings a quote fresh at its
observation looked older by the decision's elapsed time (the gateway's read, the index window,
the core's read: about four seconds), so every publisher close was refused before anything was
cancelled. Now, for an action that is not an opening (a close, a reduction, a stop change), after
the gateway's decision and immediately before the core executes it, the binding's reference time
is refreshed, and refreshed again at every read of that execution: each read is stamped at the
moment it is made (`IndexExitPaperBroker.refreshed_reference_time`, entered by the runtime's
`_PaperCoordinator`); afterwards the decision's reference time is set back. At every read, not
once: the close's re-price after its cancels comes seconds after the action starts, and a
reference time fixed at its start would judge that read stale after both exits had already been
cancelled (measured on the fake: the share then left without either exit). An opening keeps the
decision's reference time, its clamp and its send deadline exactly. No limit is changed: a quote
older than the limit at its own observation is still refused, and both exits then stay.

**One opening per journal** (the lead's decision, the owner's to reverse). Once the experiment's
submission journal holds an opening, a second opening is refused (`ONE_OPENING_PER_JOURNAL`),
whatever the count, by the binding and again at each frame. The cap alone would let a second
bracket through after an index-fired exit or an unfilled entry.

**The reconciliation rule.** Every working order of the experiment while the ledger or the broker
holds no share is an open exception (`PAPER_WORKING_ORDER_WHILE_FLAT`) naming the order; while one
is open no opening is sent. The entry the core is working, unfilled, and its exits (held by the
broker until it fills) are not counted. Its text distinguishes two cases:

- **The broker holds no share** (whatever the ledger says; for example the share sold by hand while
  the exits work): a working sale would sell a share that is not held (a short), so the text says
  to cancel it in TWS at once.
- **The broker holds the share and the ledger does not**: the working sales are that share's
  protection at the broker. The text says DO NOT CANCEL, that the ledger disagrees with the
  broker, and to check the experiment's executions in TWS.

A working buy that is not the core's entry is named to be cancelled in either case. The product
itself cancels nothing in either case: it cancels only the sibling of an exit that has sold (the
sibling exit, above). The exception resolves when the order is gone.

**HALT.** When a sold exit's sibling cannot be confirmed cancelled, or both exits sold, or the sold
exit's group is not the two exits, the binding writes the marker `PAPER_HALT` in the runtime's
state directory, with the text of what happened. From then on no cycle acts: no post is read,
nothing is decided; the binding refuses every placement, amendment and cancel the core could ask
for; the order session refuses every placement and amendment frame (`pre_send_check`). The one
frame that still leaves is the narrow retry's cancel of the order the HALT named (below), on the
order session's own cancel path. The alert `PAPER_HALT` names the order and says to
cancel it in TWS at once; it is notified at once and again on the re-alert schedule. A restart
stays halted. Only the owner clears it, the service stopped, by removing the marker after the
account has been put right by hand (the runbook).

**The narrow retry while halted** (the owner's decision of 2 December 2026). One thing still runs
under a HALT written because the sibling of a sold exit could not be confirmed cancelled: the
binding names that one order (its id and reference) in `PAPER_HALT.retry.json` beside the marker,
written before the marker, and the halted runtime retries the cancel of that order alone, at most
every `HALT_RETRY_SECONDS` (five seconds: time for the broker to answer each cancel, about a dozen
a minute at most), verifying each attempt by a read. Each attempt reads first and sends the cancel
only while the broker's own executions confirm the sale of the pair's other exit, the broker holds
no share (otherwise the order may be a held share's protection and the ledger disagrees: nothing
is cancelled), the order is listed working under the reference named, and the order named and
the sold exit are the two recorded exits of one group in the record of what was sent (a retry
record edited by hand to name another order cancels nothing); then it reads again. A read that
fails concludes nothing. Every attempt and its reads are journaled (`PAPER_HALT_RETRY`).
The retry stops for good when a read shows the order Cancelled (alert
`PAPER_HALT_SIBLING_CANCELLED`) or Filled (alert `PAPER_HALT_SIBLING_FILLED`: the account may be
short; buying back stays with the owner); the HALT itself stays. A restart keeps the HALT and its
alert and resumes the retry from its record; a HALT of any other kind (both exits sold, a group
that is not the two exits, a marker the owner placed or rewrote by hand) retries nothing. The
retry is a cancel through the order session's own cancel path (never counted, never guarded), so
it can never add exposure. While halted, the service's wait between two cycles runs its whole
length, and the retry runs inside it at its own interval (no busy loop).

**The identity lockout** (`LOCKED_OUT`: the session under another account, or its identity check
failed). In mock and shadow mode the service then makes no broker call at all. Paper mode keeps
one exception, the lead's decision with the review: the binding's look at the exits (`watch`, at
the start of every cycle and between cycles) still runs, so it still reads, cancels a sold exit's
sibling, cancels an entry past its send deadline and, halted, retries the one cancel its HALT named
(the narrow retry). A cancel adds no exposure, and the order
session's own identity gate binds it (a cancel needs a READY session). Nothing else: no post is
read, nothing is decided, placed or amended by any path. No operator tool runs in paper mode, so a
lockout cannot be cleared here: it ends the session (the runbook).

**What the product does today, unchanged (decision 7; the owner may rule).** An unfilled close
leaves the share unprotected and reported so (the exits were cancelled for it and are not placed
again). A stop change after a restart is refused and the earlier level stands (the session amends
only orders it placed). A publisher close older than the signal-age limit is blocked while the
publisher's idea is recorded closed; nothing in the product will close that share.

**Files and tools.** In the runtime's state directory: the usual stores, `paper_sent_orders.json`,
`paper_entry_deadlines.json` and, when halted, `PAPER_HALT` (with `PAPER_HALT.retry.json` beside it
when it names the one order the narrow retry may cancel). In the order config's state directory:
the experiment's submission journal (`scripts/ibkr_paper_init_journal.py`, once) and its evidence
directory with the build record. `scripts/tb_operator.py` refuses a paper config and any state
directory a paper session used: there is no operator tool in paper mode, TWS is the tool (the one
exception is `paper-portfolio-1`'s attribution of a sale by hand: the paper portfolio mode, below;
for `paper-runtime-1` every action stays refused). The
lifecycle view and the dashboard's coverage views use the ordinary mapping loader, which refuses
the paper mapping: in paper mode they are empty.

### Running a `paper-runtime-1` session (runbook)

**Before the first session of this path.** The first supervised session of the staged experiment
(`paper-test-3`) must have shown each of these; if any failed or was not observed, this path must
not run:

- the paper account accepts market SELL orders conditioned on the index (trigger method "Last"),
  and the held children are PreSubmitted, not Inactive;
- the broker's echo carries every compared field identically (the direction flag included), and
  keeps the parent, quantity, order type and side while the children are held and after the
  parent fills;
- an index-fired release on the index's last, filled at market;
- the one-cancels-all group cancels the sibling, with its Cancelled status observed and timed, and
  what a manual cancel of one exit does to the other;
- an amendment of a level confirmed by echo, the old level gone;
- the index at market-data type 1 with its own last-trade time; how fresh that time is, how long a
  read takes, and the execution quote's ages;
- the DAY expiry of conditional children at the close;
- full echoes and executions at a reconnect;
- after a reconnect, the completed orders list the day's earlier Cancelled sibling (a restart of
  this path re-secures a sold pair from the day's executions and needs it; otherwise the restart
  ends in a HALT that is false but safe, see "During the session");
- what TWS does to the children when a cancel of the parent races its fill;
- in what order a decision's reads run, and the actual slack between the opening's send deadline
  and its last frame. On the fake the order is: the gateway's execution quote, the index (its
  window), the core's last execution-quote read, then the order session's own reads, its quote
  for the exits' value, and the frames. With the session's production stream timings (each quote
  read waits out a settle of one second) the last frame left about 0.9 s before the deadline, the
  clock unpinned and the index printing about every second, as it does in a market
  (`tests/test_r2p_production_timings.py` writes the measured slack to its output); with the
  tests' shorter timings, about 2.9 s. How often the index prints during its read matters: its
  own time is a whole second, and on the fake an index that prints only when its read subscribes
  kept that time up to a second older, which brought the deadline before the last frame at the
  worst phase of the second (the opening refused before anything was sent);
- a publisher close with the session's own timings: on the fake each of the close's quote reads
  is aged by its own read and its sides' ages at observation, about 2.1 s, against the policy's
  `max_quote_age_seconds` (the room is that limit less this age);
- the account flat at the end, with no working order of any experiment.

**The day before, after the close.** On the session's clean, pinned checkout: run and record the
full suite with the broker SDK, `scripts/ibkr_paper_build_record.py record --log <a new file
outside the checkout> --out <order state_dir>/ibkr_paper_orders/paper-runtime-1.evidence/build-<commit>.json`
(the experiment's own evidence directory, above). The runtime's state directory, the order config's state directory,
the replay file and the suite's log all live outside the checkout. Create the experiment's journal
once (`scripts/ibkr_paper_init_journal.py --config <order config>`).

**The session's approval.** The owner's approval of a session names the checkout's commit and its
build record, the paper account, the experiment's new journal, and the four digests the start
message prints (the runtime config, the lexicon, the replay file at start, the committed mapping).
In it the owner also states that he accepts:

- an anchored entry lives about one to three seconds, then it has filled or it is cancelled. Its
  send deadline is the earliest of the post's publication plus the signal-age limit, the index
  value's own time plus its age limit and the execution quote's older side plus its age limit
  (three seconds in the approved setup): a limit at the ask fills at once, or the entry is
  cancelled at that deadline. An opening the deadline refuses before its first frame sends and
  counts nothing;
- one opening per journal counts ATTEMPTS, not fills: an opening that reached the journal counts
  whether it filled or not (cancelled unfilled at its deadline, or refused at its transmitting
  frame). So one missed fill ends the session with no trade, and a new journal needs a new
  approval.

**Before the start.**

- In TWS: the account holds no SPY share and no order of any experiment works, the staged
  experiment's included.
- The clock is synchronised (network time on): the index's freshness is measured against it, and
  a clock running behind exchange time would hide stale data.
- The replay file is empty or holds only this session's posts, private (mode 0600), the owner's
  own (an operator session: the file the writer started for it, its first record and this
  session's lines).
- The alert channel is watched for the whole session: `PAPER_HALT`,
  `PAPER_WORKING_ORDER_WHILE_FLAT`, `PAPER_SENT_RECORD_NOT_WRITTEN`, `PAPER_REPLAY_LINE_NOT_LIVE`
  (a live session) or `PAPER_OPERATOR_LINE_REFUSED`, `PAPER_OPERATOR_CHAIN_BROKEN` and
  `PAPER_OPERATOR_NEW_FILE` and `PAPER_OPERATOR_LINES_NEVER_READ` (an operator session),
  `UNPROTECTED_POSITION`, the broker alerts and
  the watchdog's `HEARTBEAT_STALE`; with the collector's delivery file, also
  `DELIVERY_SOURCE_STOPPED`, `DELIVERY_SOURCE_RESUMED` and the collector's
  `DELIVERY_COLLECTOR_STOPPED`, `DELIVERY_COLLECTOR_GAP` and
  `DELIVERY_COLLECTOR_TEST_MODE` (below).
- An operator session only: its three preconditions hold, for the whole session (the operator
  session's paragraph below): nothing running as your user writes the instruction file but your
  own writer (the agents and workers that run under your account are processes running as your
  user: stop them, or keep them away from that file); the machine does not sleep; its clock is
  not stepped.
- Start the service (`scripts/run_service.py --config <paper runtime config>`). Its start message
  prints the session inputs; the approval names exactly those digests. Any `BUILD REFUSED` or
  replay-file refusal: do not start.
- Start the heartbeat watchdog at once (below) and see its first check pass.

**Who writes the replay file, and how** (the lead's reading, the owner's to accept; for lines the
owner writes himself the owner has since decided the operator session below, DECIDED 89 and 91,
whose lines say truthfully that he wrote them). In a live session, every line of
a session's replay file is written by the owner, for that session, at the moment he gives the
instruction. It is the owner's instruction in the publisher's format (one `SourcePost` record per
line), recorded as such in the session's evidence, and never evidence of what the publisher said.
Its `published_at` (and `received_at`) is the moment he writes it, in UTC, and the signal-age rule
(90 seconds in the approved setup) counts from it: a line the runtime reads later than that is
retained and not acted on. Its `provenance` is `LIVE_API_USER_CONTEXT`, with `verified_author` and
`text_complete` true. That label is the format the runtime decides at the moment it reads a line
(`RuntimeService._handle`); it is not a claim about where the text came from. A line with any
other provenance is refused by the provenance lock (above) before anything acts on it, and alerted
(`PAPER_REPLAY_LINE_NOT_LIVE`); if its instruction still stands, write it again as a live line at
the moment it is given. A line published before the runtime's first start is never acted on.
Append one line at a time at the end of the file; it stays private (mode 0600).

**An operator session** (`[paper] instructions = "operator"`). The owner writes every line himself,
on the session machine, with the one writer, and with nothing else.

*Three preconditions, for the whole session* (the reviewer's round 5). Each is the owner's to keep;
the product cannot check them:

1. **Nothing but your writer writes the instruction file.** The chain proves the order and the
   integrity of lines once they are fixed; it does not prove who wrote a line. Anything running as
   your user (your macOS account) can add a line in the writer's format, with any time it likes, or
   rewrite the lines the service has not read yet, and the service acts on such a line as yours.
   The agents, workers and other automation that run under your account are processes running as
   your user: for the session, stop them or make sure none of them touches that file.
2. **The machine does not sleep.** A line written before a sleep is read after it, and is then too
   old (refused), or the session's exits go unwatched meanwhile.
3. **The clock is not stepped.** Your stamp and the service's clock are the same clock. If it steps
   back between your writing a line and the service reading it, the line looks younger by the size
   of the step and can be acted on more than 90 seconds after you wrote it (a step forward only
   makes lines look older, which is safe). Keep network time on and do not set the clock by hand.

What you do:

- Keep the operator's file in a folder of its own: never in the S&P 500 collector's folder, and
  never point an operator config's `[source] file` at the collector's delivery file. The writer
  refuses a file it did not start (below), but a forced new file would move the collector's file
  aside.
- Before the start, create the session's file: `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python
  scripts/paper_operator_line.py --config <paper runtime config> --new-file` (an earlier file at
  that path is kept as evidence, renamed `<file>.<UTC time>.kept`). The new file holds one line,
  its first record, and no instruction. Use a state directory no live session used (it is refused
  otherwise, and the reverse).
- To give an instruction while the service runs: `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python
  scripts/paper_operator_line.py --config <paper runtime config>`, then type the instruction at
  its prompt and press Enter. Typed there, the text never enters the shell's history, needs no
  quoting, and no recalled command can write it again. (The text may also be given as one
  argument, in SINGLE quotes: in double quotes the shell would replace `$SPX` with nothing.) It
  prints the line it wrote, its number and its stamp. The 90 seconds run from that stamp: the
  service reads the file every cycle (`cadence_seconds`), so a line is normally read within one
  cycle; one read later than 90 s after its stamp is blocked and not acted on. Never edit the
  file, never write a time: the writer has no time argument. Never re-run an earlier writer
  command from the shell's history.
- The writer says "the same instruction as line N, written at T": nothing was written. That
  instruction is already in the file and was (or will be) acted on. Write it again only if you
  mean a second one (a second reduction, a new opening after the first idea closed): the same
  command with `--again`.
- The writer says "is not this writer's operator file" or "is empty and was not started by this
  writer": nothing was written or changed. Check the config's `[source] file`. If it names another
  program's file (the collector's), correct the config. If it really is the session's operator
  file (for example an empty file an older writer started, before first records existed), start
  it anew with `--new-file --force`: the file found there is kept aside, untouched.
- `PAPER_OPERATOR_LINE_REFUSED`: that line was not acted on; if the instruction still stands,
  write it again (a new line). `PAPER_OPERATOR_CHAIN_BROKEN`: the file was changed; every later
  line of it is refused. Start a new file (`--new-file`; the old one is kept as evidence) and
  write the instruction again. The writer itself refuses a broken file. Nothing in a refused line
  was acted on.
- Start a new file only after the service has read every line of the old one (or after a
  break). `--new-file` refuses while the service's store shows a line not yet read, and names it:
  wait one cycle and run it again. While the service runs, wait; do not force. `--force` (a
  service stopped or hung) starts the new file anyway: the lines it names are NEVER read, nothing
  of them acts. The writer prints their numbers; the new file's first record keeps them; the
  service alerts `PAPER_OPERATOR_LINES_NEVER_READ` with their numbers at once (at each start,
  and when it switches to the file) and repeats it on the session's schedule until you
  acknowledge it. Then: write again any instruction among them
  that still stands (the kept file holds them, by number), and acknowledge: `... --config <paper
  runtime config> --acknowledge-unread`. The alert then stops (`PAPER_OPERATOR_UNREAD_ACKNOWLEDGED`
  is journaled). With no runtime store at the moment (before the session's first start), the
  writer cannot know what was read: it says so, the first record keeps "unread: unknown", and
  the service alerts that the same way until you acknowledge it, once you have checked the old
  file's lines (an instruction of an earlier session's file can no longer act: it is older than
  this session's first start). While the old file is moved aside and the new one created, one
  poll may find no file (a source failure, retried at the next cycle; nothing is decided).
- A SECOND NEW FILE over those lines is refused while you have not acknowledged them: a new file
  would end their alert without an acknowledgment. The writer says "acknowledge first
  (--acknowledge-unread), then start the new file": do that. If the file is broken, an
  acknowledgment after the break does not count, and the writer says "use --force": only
  `--new-file --force` then starts the new file. Forced, that alert ends WITHOUT an
  acknowledgment: the journal shows its `PAPER_OPERATOR_LINES_NEVER_READ` rows and no
  `PAPER_OPERATOR_UNREAD_ACKNOWLEDGED`, and the writer says so.
- The results are evidence about execution, never about the publisher: the session's records say
  so (above).

**A session that follows the collector's delivery file** (`format = "sp500_delivery"`, above)
instead of the owner's own replay file:

- The collector's file is the source of the one-share experiment `paper-runtime-1` ONLY, one input
  per session (the owner's DECIDED 100). With an order config naming any other experiment
  (`paper-portfolio-1` among them) the start is refused (`DELIVERY_FILE_ONE_SHARE_EXPERIMENT_ONLY`)
  at the first read of the order config, before anything is built or connected (the delivery
  file is not even read for its digest), and the service refuses that source with any other
  binding. Nor is it ever read together with operator-authored lines: a config with this format
  and `[paper] instructions = "operator"` is refused when it is parsed, before any connection
  (`DELIVERY_FILE_NOT_WITH_OPERATOR_LINES`: a session reads one input). And it is read only as
  declared: a config of the owner's own format (no `format`; live or operator, either experiment)
  that names it is refused at start (`DELIVERY_FILE_NOT_DECLARED`) when the file's first complete
  line, judged by the delivery source's own parser, is one of the collector's: right after the
  file's digest, before the state directory or the runtime store exists (an empty file passes:
  "Before the start, the format", below).
- The collector writes every line. The session's runtime reads the timeline never: its paid reads
  stay the collector's alone, under the owner's allowance.
- The delivery file's digest at start (`PAPER_SESSION_INPUTS`) covers only the posts delivered
  before the session; every post delivered afterwards is the session's input. The approval names
  that digest knowing this.
- The file holds the whole record window. Every post published before the runtime's first start
  is consumed and journaled by identity (`POST_BEFORE_FIRST_START`) and never acted on. With a new
  state directory per session, the first start is the session's start.
- The runtime's state directory and the order config's state directory live outside the S&P 500
  record's private root: the owner's review reads that folder, and the runtime opens nothing there
  but the delivery file, read only. When the config is parsed (and again at the assembly), any of
  the runtime's write paths (`paths.state_dir`, `paths.halt_file`, `notify.log_file`,
  `notify.alerts_file`, `interpreter.review_log_path`) that lies in the delivery file's folder,
  however it is spelled (a symlink, `..`, another letter case, the folder itself), is refused
  (`DELIVERY_WRITE_PATH_INSIDE_COLLECTOR_FOLDER`, naming the keys). The order config's own
  `state_dir` is refused the same way as soon as that private config is read, before the build
  record and any session (`runtime.paper.build_broker`). Only that folder is known to the runtime,
  not the whole private root: keep the rest of the root clear by hand.
- The latency chain: the collector's poll (its configured cadence), then the runtime's next cycle
  (every five seconds), then the decision. Lateness counts from the post's publication: a post that
  reaches the runtime too late is refused as stale (`SOURCE_STALE_OR_FUTURE`), never sent late. A
  slow cadence or a low read quota shows as such refusals in the journal. `tests/dlv_latency.py`
  measures the chain offline: a stand-in of the collector's poll loop at its cadence writes each
  invented post published since its last poll, and the runtime runs its real loop
  (`RuntimeService.run_forever`) on the fake SDK session; per post it prints the collector's wait,
  the runtime's wait, the decision's work and the age at the decision against 90 s. The worst case
  is about the collector's cadence plus the runtime's cadence plus a cycle's work. X's own delay
  before a new post can be read is not measured offline.
- A duplicate row in the signal journal (`duplicate = 1`) means the runtime was handed a post it
  had already decided: it stopped after its decision and before its cursor moved past the post,
  and the restarted process read it again. The row carries the recorded outcome, the gateway is
  not asked again (no `gate_decided_at`) and nothing is sent. A post the collector delivered twice
  is passed on once and leaves no such row. A publisher close handed again this way sends no
  second SELL (tested on the fake SDK session). Readers of the journal: the Execution page's
  lifecycle table labels the row a duplicate and leaves it out of the latency table; its coverage
  table counts it as one more signal (and execution) of its family. In paper mode that coverage
  table is empty (the paper mapping is not read there).
- The Execution page in paper mode shows a red "Mapping file unreadable: ..." where its coverage
  table would be. That is EXPECTED: the page's coverage view uses the ordinary mapping loader,
  which refuses the committed paper mapping. It says nothing about the session's own mapping,
  which the runtime loaded by its digest at start (`PAPER_SESSION_INPUTS`).
- Before the session, the preflight of the delivery file, read only, on the session's exact
  commit: `PYTHONPATH=src python -B scripts/dlv_preflight.py <the [source] file of the session's
  runtime config>`. It reads that one file through the source's own owner-only rule and parser and
  prints codes and numbers only (never a post's text, id, author or time): the file's size against
  the 16 MiB cap, the lines by kind, whether every line passes (the whole file is judged at every
  poll, history included: a line that fails stops the session at its first poll) and, if not, the
  first failing line's number and code, the collector's `tool_version` and `window` values, and the
  distribution of the id-time offsets against the 2 s tolerance. It writes nothing. Running it on
  the real file is the owner's decision; the approval names its output.
- One runtime per delivery file. Nothing in the delivery file can lock it (the runtime only reads
  it), so two runtimes following it would each decide. The approval names the one runtime, its
  runtime config and its order config, and BEFORE THE START the owner checks: exactly one order
  config names the experiment (`orders = "paper-runtime-1"`), and no other service process is
  running (`pgrep -fl scripts/run_service.py` prints nothing). What the fake SDK session shows: a
  second runtime on the FIRST one's order config is refused at its start (the experiment's journal
  is held under an exclusive lock for the session's life; the start ends with a `CounterLocked`
  traceback, not a plain refusal). A second runtime with its OWN order config, on the SAME account:
  its opening was refused before any frame by the order session's pre-trade guard
  (`SUBMISSION_COUNT_MISMATCH`: the broker showed the first runtime's three orders of the
  experiment, its own journal none), and its reconciliation then flagged the account
  (`RECONCILIATION_DISCREPANCY`: the broker holds a share its ledger does not;
  `PAPER_WORKING_ORDER_WHILE_FLAT` for the first runtime's exits), while the first runtime (the
  same client id: the fake models one client) saw nothing wrong. Those two alerts, from a runtime
  that did not open the share, are the after-the-fact sign of a second runtime on the account. The
  guard counts the broker's orders once per session, at its first submission's reads; with that
  count taken before the first runtime placed (as when both read the post in the same second), the
  second opening was still refused, by the position cap (`POSITION_CAP`: the account's position and
  working buys are read again at every submission). Two openings would need both runtimes to read
  the account before either's entry shows at the broker: not shown on the fakes, and nothing else
  in software prevents it (a finding for the runtime's reviewer). Both runtimes give the post's
  orders the same references, and the second took the first's fill for its own refused opening's
  (its ledger then holds the share): with two shares at the account, the reconciliation's
  comparison of each contract's ledger with the broker is the check after the fact, not shown on
  the fakes.
- Before the start, the format: the runtime config's `[source]` says `format = "sp500_delivery"`,
  and the start message shows it: its session inputs carry `delivery_rehearsal` (false) and a
  `NOTIFICATION CHANNELS:` line follows, which appear with the delivery format only. A config
  that names the delivery file without the format, live or operator, either experiment, is
  refused at start (`DELIVERY_FILE_NOT_DECLARED`, before anything is written) as soon as the
  file's first complete line is one of the collector's. A file with no such line at start
  passes (an empty file, one with no complete line yet, or one whose first line the delivery
  source's own parser would itself stop at: a kind this runtime does not know, a line that is not
  valid), and nothing the collector writes to it is acted on: a live
  config reads nothing of it (every poll refused); an operator config (`[paper] instructions =
  "operator"`) reads its lines through the operator reader and refuses every one (none is the
  writer's chain). The delivery format's own checks (every path the runtime writes, the order
  config's state directory included, kept outside the delivery file's folder, among them) apply
  to neither: keep such a session's paths out of that
  folder by hand.
- The collector, around a session. Never update the collector before or during a session unless
  this runtime was updated first: a collector that writes a line of a kind or shape this runtime
  does not know stops the source (`UNKNOWN_KIND` and the like), and the session ends. One update is
  accepted early: the heartbeat line `ALIVE` (read past, never journaled, no alert yet). The
  approval names the collector's tree. A session on the publisher's own posts never runs on a
  collector in TEST MODE; `[source] rehearsal = true` is for a rehearsal only.
- A collector that crashes is NOT seen by the runtime. It writes `STOP` only on an orderly stop,
  never on a crash, a kill or the machine sleeping: the delivery file then simply stops growing,
  which looks like a quiet publisher. No opening is then delivered (safe), and no publisher close
  either (the share's exits stay at the broker, as with a close refused as stale). So, for the
  whole session, the owner watches the collector itself: its terminal, or its hourly `ALIVE`
  print, at the interval the approval states, and the session has the time bound the approval
  states. A collector found dead: engage the HALT and end the session (the exits are still at the
  broker; close the share in TWS, exits first, if it must not stay open).
- When the source STOPS (the alert `DELIVERY_SOURCE_STOPPED`, "Delivery file: the runtime stopped
  reading posts", at once, then on the re-alert schedule; its message opens with what to do, then
  the line and its code, and names the file last). The runtime reads no post at or after that line; nothing decided is undone; the
  share and its exits at the broker are unchanged; a publisher close delivered after the stop is
  not read and the exits stay. The generic "Repeated source failure" (`SOURCE_FAILURE`) follows
  after three failed polls: it is the same stop, not a second problem. What the owner does:
  - a bad line, a post of a collector in test mode, a second line of one post id with other
    content, a file too large, an unexpected error: engage the HALT and end the session. Leave the
    collector's file exactly as it is: it is the sealed review's input and the collector's own
    record, and no message of the runtime ever tells the owner to change it. A post longer than the
    model's 20,000 characters or one whose times disagree with its id's is such a line (one post
    stops the whole source; the session's approval accepts this, or a later change refuses that
    line alone);
  - a file shortened, rotated or replaced (`FILE_SHRUNK`, `FILE_REWRITTEN`), or missing
    (`FILE_MISSING`, alerted at once): engage the HALT and end the session, unless the file was
    changed by MISTAKE: then put the collector's original file back instead (a restoration; never
    against a rotation or replacement the collector made itself, which restoring would fight);
  - a state without its prefix: start the session again with a new state directory.
  When reading resumes after a stop (the original file put back, or a test-mode run ended), the
  owner is told once (`DELIVERY_SOURCE_RESUMED`): the line reading resumed at, and that the posts
  read now may be decided late (refused as stale beyond the signal-age limit, a publisher close
  included): check the journal and the position in TWS. A "Still open: Delivery file: the runtime
  stopped reading posts" that arrives AFTER a "reads posts again" notice is a NEW stop, not the old
  one re-sent (the shared alerting titles a re-opened alert so): its message gives the new cause.
  A cause that changes while the source stays stopped is told once more ("still stopped, for
  another cause").
- Refused exits in a delivery session (every post of the publisher arrives, most of them of
  families the session never holds). Each one the session can place is classified once, the
  first time it can place it, from the ledger at that moment: one of the family the ledger holds
  keeps its alert (`EXIT_REFUSED`, re-sent on the schedule) under the title "HELD FAMILY: exit or
  amendment of <family> (you hold <contract>) not executed", fixed from then on (the family, not
  the idea: an exit of another idea of that family is titled the same). One judged quiet is told
  ONCE (`EXIT_REFUSED_NOT_HELD`) and never re-sent, its exception kept in the journal and on the
  Execution page: an exit of an asset the mapping ties to no family it carries (the session can
  hold only those families), or of a family the mapping carries that the ledger did not hold when
  the refusal was classified (no opening of the bot's working then); a share of that family
  opened afterwards does not make it loud again. Where the session cannot place it so, the
  refusal keeps the common title and is re-sent on the schedule, never told once: when its
  action has no journal row (or one naming neither a family nor an asset): a close that names no
  asset, none taken from an earlier clause, is one; when it was placed in a family the mapping
  does not carry (an exit of an open idea whose family left the mapping); when it was placed in a
  family the mapping carries while a share the ledger holds has mapping terms that are missing or
  cannot be read, so that share's family is unknown (until they can be read: the refusal is then
  classified from the ledger at that moment, or returns to the class it had); when it was placed
  in a family the mapping carries while an opening or add the bot sent may still fill (written,
  sent with its outcome unknown, or working) or has filled without its share in the ledger yet (a
  fill not yet read by the bot, or read as its order's status before its execution is applied,
  included: a close or amendment of that idea can be refused meanwhile, its entry's cancel
  unconfirmed, the close held before it is bound to the idea, or the post refused as a whole),
  until none is left so: it is then classified from the ledger at that moment, the held family's
  title if the ledger then holds the family, told once if it does not (one classified before
  that opening began keeps its class); and when the mapping placed it in no family while its asset
  contains one of the names the mapping ties to a family it carries (the family's code, its other
  roots, its aliases, those the private lexicon files under it included, its traded and reference
  symbols: SPX and SPY for the one-share experiment; whole words, any case; if a carried family's
  traded or reference symbol cannot be read, every asset placed in no family counts so). A name
  read as the asset that the mapping does not carry, even a ticker glued to its name ($SPXW,
  $SPXL), is not one of them: a close of the held share written so is told once as not held.
  Glued to digits (SPX500) or without its dollar sign (SPXW), a name is not read as an asset at
  all: such a close names no asset and is re-sent. A close with no asset of its own takes the
  asset of the nearest earlier clause of the same post that names one (a position summary's own
  lines and, in a summary post, its commentary excepted), if any, and is judged by it. While a
  share is held, read every `EXIT_REFUSED_NOT_HELD`. Posts are handled in the delivery file's
  order, not by their publication time: a close handled before the entry it closes is told once
  as not held, and the entry may then open the share. When a share is opened, read also the
  `EXIT_REFUSED_NOT_HELD` notices received just before it. A close refused after its netting (no
  usable quote once both exits are cancelled) is not such a refusal: it arrives as
  `UNPROTECTED_POSITION` and "Exit without quote" (both re-sent). None of these alerts can be
  acknowledged in paper mode.
- The alerts reach the owner only through the channels `[notify]` names in his runtime config.
  Every kind goes to every channel named (there is no severity and no filter). The defaults are the
  notifications log and the alerts file (the dashboard's Exceptions page), which push nothing to
  the screen: for a pushed notification the config needs `macos = true` (or `"macos"` in
  `channels`); the start message names the channels in effect (`NOTIFICATION CHANNELS:`) and says
  when none shows on the screen. The macOS banner shows the title, the kind and the first 240
  characters of the message: every delivery message opens with what to do and names the file only
  after those 240 characters; its full text is in the log, the alerts file and the dashboard. Every delivery alert names the delivery file's full path on every
  channel; whether pushed alerts may carry it, and whether delivery alerts may reach the owner while
  the review is sealed, are the owner's decisions.

**Liveness, for the whole session.** There is no background thread: the exits are watched (a sold
exit's sibling secured, an entry cancelled at its deadline, the reconciliation rule, the HALT and
its alerts) only while `scripts/run_service.py` runs its cycles and its waits between them. If the
process dies or hangs, nothing watches the exits and the service cannot say so. Therefore:

- `--once` is refused in paper mode (`run_service.py` refuses it before anything is built).
- Never stop the service while a share is held or an exit works. Stopping it ends the session,
  and only once the account has been put right by hand: under a HALT, after a manual action in
  TWS (below), or at the end.
- Run the heartbeat watchdog as a separate process for the whole session: a second terminal, the
  same checkout, the same paper runtime config, started right after the service's start message:

  ```
  while true; do
    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python scripts/tb_watchdog.py \
      --config <paper runtime config> --max-age 30
    sleep 10
  done
  ```

  It reads `<state_dir>/heartbeat.json` and nothing else; it never touches a broker and never
  loads the order package or the broker SDK. When the heartbeat is missing or older than 30 s it
  alerts `HEARTBEAT_STALE` through the config's `[notify] channels`, the same channels as the
  session's own alerts (they must include the one the owner watches), again every `[notify]
  realert_seconds` while it stays stale, and `HEARTBEAT_RESTORED` once it is fresh again. The
  service writes its heartbeat at the end of every cycle, halted or not: with a cadence of a few
  seconds, 30 s is several cycles (with a longer cadence, take at least three cycles plus the
  longest cycle). `PYTHONDONTWRITEBYTECODE=1` keeps it from writing bytecode under `src`: a cache
  file there makes the checkout unclean, and the build record would then refuse a restart of the
  service. Set `[notify] realert_seconds = 60` for the session, so that a stale heartbeat or an
  open `PAPER_HALT` is notified again every minute.
- `HEARTBEAT_STALE` during the session: the service is dead or hung. The exits are still at the
  broker, but nothing secures a sold exit's sibling or cancels an unfilled entry. In TWS at once:
  check the position and the experiment's working orders and put the account flat by hand (exits
  first). The session is over.
- At the end (the account flat, no working order of any experiment): stop the watchdog (Ctrl-C),
  then the service.

**During the session.**

- No opening is written to the replay file after the entry cutoff, 15:30 New York; by 15:50 New
  York the share is closed (a publisher close in the replay file, or by hand, exits first).
- Avoid restarts while a share is held: after one, a stop change is refused and the earlier level
  stands.
- A restart the same day after a pair was secured re-secures it from the day's executions, and
  needs the completed orders to list the earlier Cancelled sibling. If they do not (TWS itself
  restarted, for example), the restart ends in a HALT that is false but safe: confirm in TWS that
  the sibling is Cancelled, then follow the HALT procedure.
- Any manual close in TWS: cancel both exits first, confirm them Cancelled, then sell.
- Any manual action in TWS other than under a HALT (an order of the experiment cancelled, placed
  or amended by hand, a manual close) ends the session. No operator tool runs in paper mode, so
  nothing can settle the ledger with the broker afterwards. Finish putting the account flat by hand
  (exits first, confirmed Cancelled, then the share sold), then stop the service.
- `PAPER_WORKING_ORDER_WHILE_FLAT` says one of two things. "CANCEL ORDER ... AT ONCE" (the broker
  holds no share): cancel that order in TWS and confirm it Cancelled. "DO NOT CANCEL" (the broker
  holds the share, the ledger does not): keep the exits, they protect the share; compare the
  experiment's executions in TWS with the ledger. The disagreement cannot be settled on this path:
  close the share by hand (exits first) and end the session.

**The three unchanged behaviours, by hand in TWS (exits first).**

- An unfilled close (the share reported unprotected, both exits already gone), or a close refused
  after its cancels (`EXIT_WITHOUT_QUOTE` with `AFTER_NETTING`: no usable quote for its re-price,
  both exits already gone): place a stop or sell the share in TWS.
- A stop change after a restart (refused; the earlier level stands): accept the earlier level, or
  cancel both exits and close in TWS.
- A late publisher close (blocked; the idea recorded closed): cancel both exits in TWS, confirm
  them Cancelled, then sell the share.

**HALT** (the alert `PAPER_HALT`). At once, in TWS: cancel the order the alert names (the runtime
retries that one cancel too, and alerts `PAPER_HALT_SIBLING_CANCELLED` once a read shows it
Cancelled, or `PAPER_HALT_SIBLING_FILLED`: then the account may be short); check the position (a
negative one is a short: buy it back) and that no order of the experiment works. Then stop the
service, keep the state directories for the record, and only then remove `PAPER_HALT` (and
`PAPER_HALT.retry.json` beside it) from the runtime's state directory. With one opening per journal
the session is over; another needs a new approval. During a HALT a `HEARTBEAT_STALE` may mean
only that a retry attempt is waiting on a broker that does not answer: its reads and its cancel
each wait up to the order session's request timeout (ten seconds), so one attempt can hold the
service for minutes and starve the heartbeat. The instruction is the same: act in TWS.

**An identity lockout** (the alert `BROKER_IDENTITY_MISMATCH`). It cannot be cleared on this path:
there is no operator tool in paper mode. It ends the session. The binding keeps securing the exits
meanwhile (a sold exit's sibling, an entry past its deadline); put the account right in TWS (exits
first), then stop the service.

**After the session.** The account flat, no working order of any experiment; keep the journal, the
evidence and the runtime's state directory.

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

## Paper portfolio mode (`paper-portfolio-1`; NOT authorized to run)

The owner's decision of 2 December 2026 (DECIDED 80): ONE reusable paper portfolio session, run by
the runtime in `mode = "paper"` INSTEAD of `paper-runtime-1` when the private order config names the
experiment `paper-portfolio-1` (`orders = "paper-portfolio-1"`). The owner merges it and approves the
paper campaign; nothing here runs before. Code: `ibkr_orders/caps.py` (`PAPER_PORTFOLIO_1`,
`PortfolioRules`), `ibkr_orders/portfolio.py` (the campaign journal and the rules),
`ibkr_orders/portfolio_binding.py` (`PortfolioPaperBroker`), `runtime/portfolio.py` (the sizer and
the round-trip count), `runtime/paper.py` (the assembly, by experiment), `config/paper_portfolio_1.toml`
(the committed portfolio mapping, loaded by its digest, `runtime.paper.PORTFOLIO_MAPPING_SHA256`).

**Phase 1 has one route**: the ETF family the owner approved for paper and simulation (DECIDED 7),
as shares with a LIMIT entry (DAY) and a protective STOP held at the broker (and a LIMIT target when
the idea states one), long only, regular hours only, with every one of that family's approved terms
(the entry rule, the stop rule, the session) except its size. The second phase (the index setup) and the
third (the commodity futures) are not built; the hand-back lists what each needs.

**What stays exactly as in paper mode** (the section above): every lock (the paper account the
order config names, the paper environment, Read-Only refused, the committed mapping by its SHA-256,
mode "paper" running nothing else, the build record, now in `paper-portfolio-1.evidence`, no
operator tool but one (`init`, `list`, `history` and `attribute`, for a sale by hand: the runbook
below; the service applies the attribution, never the tool), the private replay file, the
session's input digests); one way to the wire (every
placement and amendment through the guard, its re-check at the frame, the journal and the wire
permit; every cancel through its own permit); protection believed only from the broker; the
sibling of a filled exit secured or the HALT; the send-time deadline of an opening and the cancel
of an entry still unfilled at it; the reconciliation rule; the HALT itself.

**What the mode removes** (the owner's words: "Remove the experimental one-share, one-opening and
submission-count caps from that mode"): the one-share limits per order and net, ONE OPENING PER
JOURNAL, and the count of submissions. They still bind `paper-runtime-1` and the three staged
experiments, whose caps digests are unchanged.

**What keeps the mode safe instead**, each a rule in code with a test that it refuses (every number
a code constant in `caps.PAPER_PORTFOLIO_1.portfolio`, the owner's to accept or change at merge):

- *Instruments.* Only the families of the committed portfolio mapping with a route
  (`PortfolioRules.routes`); each contract confirmed at the broker before its first order: resolved
  by the session to exactly one contract id, recorded in the campaign journal, the same id required
  at every later start (`ContractChanged` refuses the start otherwise) and on every frame
  (`CONTRACT_NOT_CONFIRMED`, and the wire's pinned contract id).
- *Size*, from the BROKER'S OWN reported balance (`NetLiquidation` in USD, read at every start (the
  check's code, never the amount, in the journal's start line), once for each post that opens or
  adds, and again by the session for every order it places; never a number in a config), by ONE
  rule: an idea's entry-to-stop risk at most a quarter of one percent of the
  balance; an idea's notional (and every BUY) at most a tenth; the contract's long notional
  (held, working and this) at most a fifth; everything held at most the balance (no leverage);
  whole units rounded down to a multiple of twelve, so that a half, a third or a quarter of an
  opening is whole; a size of zero is HELD (`PORTFOLIO_SIZE_ZERO`). The sizer
  (`runtime.portfolio.size_openings`) runs between the mapping policy and the gateway and gives the
  family's terms exactly that size; the binding refuses any BUY whose size the sizer did not decide
  for its reference (`PORTFOLIO_SIZE_NOT_DECIDED`); the guard re-checks the notional, the
  contract's and the gross bound and a bracket's risk on every frame. An addition is sized against
  the idea's own risk and notional already used; an addition whose idea the ledger does not hold
  (unknown, or flat) is held outright (`PORTFOLIO_ADD_IDEA_NOT_HELD`), never sized as an opening.
- *The balance.* Unreadable (`PORTFOLIO_BALANCE_UNKNOWN`), or more than a tenth away from the
  campaign's balance recorded in the journal's header (`PORTFOLIO_BALANCE_OUT_OF_TOLERANCE`): every
  opening and addition is held; exits, protection and amendments go on.
- *The frame's ceiling at the wire* (the review's C11): the session's own last check of every
  frame, after the guard and before the count, refuses a frame whose notional (its quantity at its
  own price: a limit's limit, a stop's stop) is above the gross limit widened by the balance
  tolerance, against the campaign's balance in the journal's header: eleven tenths of it
  (`PORTFOLIO_FRAME_ABOVE_CEILING`; nothing counted, nothing sent; no campaign balance, no frame).
  It never binds before the rules on a BUY: an opening or an addition is at most a tenth of a
  balance read within a tenth of the campaign's, a tenth of the ceiling. A SELL is never more than
  what is held, and what is held was bought within the contract's fifth of such a balance, so a
  SELL reaches the ceiling only at a price five times its entry; short of that it stops only a
  frame the code got wrong.
- *The runaway stop* (NOT a submission cap; the owner asked for none and may remove this): one more
  submission that would make more than twenty in any sixty seconds or more than two hundred in any
  twenty-four hours HALTS the session (the HALT marker and alert of paper mode; nothing more is
  sent). The journal's own times decide, and the frames this session sent count again on the
  monotonic clock (the review's D4: a jump of the wall clock forward cannot let them out of the
  window; a jump back counts the journal's future times); across a restart only the journal's
  times remain. Cancels are never counted. It is ABSOLUTE (the owner's C7,
  3 December): it refuses a protective stop too. An alert of its own, in the same cycle
  (`PORTFOLIO:RUNAWAY_PROTECTION`), names each idea whose shares may lack protection: when the
  frame it refuses is a stop (the floor's stop placed again, a stop of a bracket, a stop's
  amendment; an exit or a target is not protection), and, in the cycle it halts the session, every
  held idea whose stop is not listed working for what it holds (a close's sale refused after its
  cancels: the HALT then refuses the stop placed again). It gives the idea and the contract by
  name, what is held and what the broker last listed for that idea. The HALT's own text says it too
  (the review's round 5): when the runaway stop engages, it names every held idea, its contract and
  its id, what it holds and its stop as the session last saw it, so the `PAPER:HALT` alert delivers
  it every cycle, also when that cycle's refresh did not run and after a restart. Verify the
  position and the working stops in TWS at once; the session stays halted.
- *Entries are DAY orders; GTC only on protection* (a stop, or a child of an entry):
  `ENTRY_NOT_DAY`, `TIF_NOT_ALLOWED`. Nothing outside regular hours.
- *The halt of new exposure* (DECIDED 89, point 4). While any held idea's STOP is not confirmed
  by the broker's listing (working for what the idea holds less its exits the broker lists working;
  and no open `UNPROTECTED_POSITION`, `PROTECTION_UNVERIFIED`, `EXIT_OUTCOME_UNKNOWN` or
  `EXIT_CANCEL_UNCONFIRMED` for it: an exit that may have sold or may still sell confirms nothing),
  no opening and no addition is sent in ANY idea of the session: the sizer holds them
  (`PORTFOLIO_PROTECTION_UNCONFIRMED`) and the binding asks again, fresh, before every BUY and
  refuses its frame. Exits, protective orders and their amendments still pass. It is journaled
  when it starts and when it lifts (`PAPER_PORTFOLIO_EXPOSURE_HALTED`,
  `PAPER_PORTFOLIO_EXPOSURE_LIFTED`) and alerted while it lasts (`PORTFOLIO:EXPOSURE_HALT`: what
  each idea holds and what is missing). It lifts by itself once the broker lists that stop again,
  or the idea is flat; a read that fails keeps it. A held idea whose TARGET is not working (not
  listed, or recorded by the core as not replaced) never holds the halt: it is alerted on its own
  (`PORTFOLIO:TARGET_MISSING`: what is held, the stop that works, that the target is not working
  and why, and what the operator can do).
- *The floor* (DECIDED 89, point 1; the core's one additive switch
  `ExecutionConfig.restore_stop_beside_target`, set only by `PORTFOLIO_EXECUTION_OVERRIDES`). When
  a close or a reduction ends without flattening an idea after its netting cancelled the idea's stop
  and target (no usable quote after the cancels, a refused or failed submission, a part fill whose
  rest is cancelled at its bounded life), the core first applies every fill, then places the STOP
  again for what the idea still holds (the smallest of the ledger, the broker's room and what the
  exit left unfilled), never beside an exit that may still work, and `_maintain_protection`
  confirms it from the broker's listing. An idea WITH A TARGET gets its stop back too (the bounded
  mode of `paper-runtime-1` leaves that idea to a human): the target is not placed again (beside
  the stop, outside one group, the two could sell more than is held) and
  `PROTECTIVE_TARGET_NOT_REPLACED` records it. After a refused or incomplete close the publisher's
  idea is closed in the interpreter's book: the bot does not act on it again (a later close, stop
  change or target change of it is held, `NO_OPEN_IDEA_IN_CONTEXT`), and no instruction can set a
  new target for it. The shares stay protected by the stop until the owner sells them by hand in
  TWS (the runbook: a refused close is completed by hand) or the stop fires; the
  `PORTFOLIO:TARGET_MISSING` alert says so.

**Positions held for days.** The protective orders are good-till-cancelled
(`runtime.paper.PORTFOLIO_EXECUTION_OVERRIDES`: the bounded exit mode with `protective_tif = GTC`):
they stay at the broker overnight and work again at the next regular session (a stock stop never
fires outside regular hours: a gap at the open is not protected). Nothing is assumed after a
restart: at each start the session reads the day's executions and the positions, confirms the
contract against the journal, journals the day's executions of the experiment, and writes one start
line; the core then reads positions, working orders and executions before anything is decided. The
experiment's own position is implied by every fill the campaign journal holds (the broker reports
today's executions only), so a position held overnight is not taken for a disagreement. A
PROTECTIVE ORDER MISSING AT A START (the broker no longer lists it): the product places nothing on
its own; the core reports the position unprotected (`UNPROTECTED_POSITION`, alerted), new exposure
in every idea is halted (above), and the owner protects or closes it in TWS (the core's rules,
docs/OPERATIONS.md). An own order the broker does not list in a read protects nothing until it does.

**One journal for the campaign.** The experiment's journal
(`<order state_dir>/ibkr_paper_orders/paper-portfolio-1.submissions`) and the runtime's state
directory continue across restarts and days; nothing ends with a day or an opening. Created once:
`python scripts/ibkr_paper_init_journal.py --config <order config> --campaign-balance <USD>` (the
campaign's balance as the owner approves it; required for this experiment only). Its records: the
header with the campaign's balance; every submission (fsync'd before its frame); every contract
confirmed; every execution of the experiment (no price); one line per session start. Its integrity
is checked at every start (the chain, the head anchor, the header, every record, one contract line
per symbol, one fill line per execution); anything else and nothing can be placed. Its growth: at
most two hundred submissions a day (the runaway stop), one line per fill, per contract and per
start.

**Reconnect.** A lost session (TWS's daily restart, a network loss) is replaced by a new one of the
same order config, connected through every check again (identity, order mode, the contract against
the journal, the baseline); the service then runs its full resync before new exposure is allowed. A
session under another account locks the service out, as in every mode.

**The HALT and its narrow retry** are paper mode's (above). The stop and target of one entry are one
pair, like the index pair: a sold exit's sibling is secured or the session HALTS (a group that is
not exactly the two exits HALTS too); the runaway stop HALTS as well. The narrow retry judges the
named order's IDEA (the review's D5): it may cancel that sibling only when the pair's other exit
sold everything that idea held in the ledger and the broker's position equals exactly what the
contract's other ideas hold there (each with its own stop); otherwise, as in paper mode, it
withholds its cancel while the broker holds any share, and the HALT's alert stays until the owner
acts. The HALT itself stays either way.

**Timing, measured on the fake with the order session's production reads, the clock flowing** (no
limit was changed). An opening's last frame leaves about two seconds before its send deadline (the
execution quote's older side plus its age limit binds; this route has no index read): a broker
about two seconds slower than the fake refuses openings at the deadline, nothing sent. A PUBLISHER
CLOSE completes since the runtime correction's close fix (the reference time refreshed at every
read of a non-opening action): measured over ten closes of an idea with a stop only and ten of an
idea with a stop and a target, every one EXECUTED and flat; from the stop's cancel to the sale
about one second (1.01 to 1.07 s); each exit read judged at most 2.12 s old (its own one-second
read and its sides' age at observation) against the policy's `max_quote_age_seconds`, so the room
is that limit less about 2.1 s (about 2.9 s at five seconds, about 0.9 s at three). A failure AFTER
the cancels needs the quote to become unusable within those seconds (a feed that stops printing, a
quote that is not live, a machine stalled longer than the room); the floor then gives the stop back
(measured with a genuinely stale quote, which waits its whole eight-second window: about eight
seconds without a stop) and the owner completes the close by hand in TWS. IMMEDIATELY BEFORE A
STOP'S CANCEL (DECIDED 94) its dry check judges the quote it has just read with the close's own
rule: the execution core's `[policy] max_quote_age_seconds` and clock, handed to the binding once
at start (`runtime.paper.hand_limits`), the age being the service clock read after the quote
returned less the quote's `received_at` (`ibkr_orders/portfolio_binding.quote_age_problem`, the
same as `ExecutionCoordinator._usable_quote`). A quote that goes stale between the target's cancel
and the stop's therefore KEEPS the original stop working: no sale, the close refused
(`PROTECTIVE_CANCEL_UNCONFIRMED`; the binding's `PORTFOLIO_QUOTE_STALE_AT_STOP_CANCEL` in the
core's journal and `PAPER_PORTFOLIO_STOP_KEPT_QUOTE_STALE` in the service's), the missing target
alerted, no share without its stop. A stop SHRUNK to make room for a publisher's reduction is
judged the same way (`PORTFOLIO_QUOTE_STALE_AT_STOP_SHRINK`; the lead's decision, which extends the
owner's word "cancelling" in DECIDED 94 to this shrink): a stale or unreadable quote refuses the
reduction and keeps the stop at its whole size; in that cycle the core may still amend the idea's
target down, and the next cycle sizes it back (two amendment frames, both counted toward the
runaway stop). No other resize is judged: the core's upkeep, the sibling of a filled exit and a
flat idea's cancel are not. A flat idea's cancel skips the checks only when, at that moment, the
ledger's total in the contract, the broker's position read in the same sync and the campaign
journal's implied position all agree (the review's round 5); otherwise it is judged as any other. A
limit not handed over fails closed (`PORTFOLIO_CLOSE_QUOTE_LIMIT_UNKNOWN`). The cost: this check
reads once, so a read slower than the room left at that moment refuses a close that would otherwise
execute (the stop kept), and the owner completes it by hand. Until the owner decides otherwise
every publisher close is to be watched.

**Liveness.** The service must run, with the heartbeat watchdog watched, during every regular session
in which anything is held or works: an execution while it is down that has aged out of the day's
executions by its next start leaves the campaign journal and the broker disagreeing, and from then
on every order in that contract is refused for the rest of the campaign (`POSITION_DISAGREEMENT`).
Nothing in TWS or in the product settles the journal; the stops already at the broker keep working.
The runbook below says what the owner does then ("When trading in a contract has ended").

**Several ideas in one contract.** The execution layer holds them (the core attributes each fill
to its idea; the binding and the guard net and dry-check each idea's pair). Today the interpreter
holds a second opening on the same side while the publisher's first idea on that asset is open
(`EXISTING_OPEN_IDEA_SAME_SIDE_IN_CONTEXT`), and then every follow-up on that asset
(`MULTIPLE_OPEN_IDEAS_IN_CONTEXT`); two ideas are held in one contract only when the publisher's
first idea was recorded closed while the bot still holds it (a late close). Changing that is an
interpreter decision for the owner.

**The count.** `python scripts/paper_portfolio_count.py --state-dir <runtime state dir>` (reads
only) prints the completed round trips per family against the target of thirty-six and which of the
owner's four kinds each included (an overlapping idea, a reduction, an amendment, a reconnect):
counts only, no level, no account. A round trip counts once its idea is flat in the ledger and the
reconciliation in effect right after its end was clean, or the broker's position read caught up
(the first clean one after the end, with no fill of any idea in between); a later clean one after
another trade never counts it. An idea ended or reduced by the owner's attribution of a sale by
hand (the runbook below) is a MANUAL INTERVENTION: reported on its own line, never among the
thirty-six, also when the publisher closes it later. An idea the ledger still holds while the last
reconciliation found the broker holding less of its contract (a sale by hand not yet attributed,
say) is never counted and never shown as open: it is reported "held by the ledger, not by the
broker: not counted" (every idea held in that contract: the count cannot tell which was sold).

### Running the paper portfolio campaign (runbook)

**Before the first session.** The broker must have been shown, on the paper account, everything the
paper experiments' first session must show (the section above) that this route uses, and in
particular: a bracket whose parent is a DAY limit and whose stop (and target) is GTC is accepted; the
GTC stop stays working after the parent fills, through the session's end, overnight and across a
TWS restart, and is listed again (same order id, client id, reference and parent) after a
reconnect; it works again at the next regular session; an amendment of its price and of its
quantity is confirmed by the broker's listing; its one-cancels-all target is cancelled by the
broker when the stop fills (and the stop when the target fills); the account summary reports
`NetLiquidation` in USD; the day's executions are reported after a reconnect.

**Once.** Record the build in `paper-portfolio-1.evidence`, create the campaign journal with the
approved balance, and keep the runtime's state directory, the order state directory and the
replay file outside the checkout, as in paper mode.

**Every trading day.** Start the service before the open (never with `--once`, which paper mode
refuses); the start message prints the session inputs; keep the watchdog and the alert channel
watched (`PAPER_HALT`,
`PAPER_WORKING_ORDER_WHILE_FLAT`, `UNPROTECTED_POSITION`, the broker alerts, the heartbeat). Do not
stop the service while anything is held or works, except to act on a HALT (a sale by hand stops it
once, to remove its HALT: the runbook below).

**While the broker is unavailable** (the review's C9). An open `FAILURE:broker` alert (a lost
session, a read that fails, TWS restarting or waiting for its login) means nothing is watched: no
reconciliation, the halt of new exposure not brought up to date, no floor's stop placed again, and
a sold exit's sibling secured only while the order session itself still answers; otherwise the
broker's own one-cancels-all group is all that cancels it. Watch the session's orders and
positions in TWS until the alert clears and the next reconciliation is clean.

**The opening gap.** A stock stop works in regular hours only. A price that opens below a held
idea's stop was not protected overnight, and the stop then triggers at the open as a market sale,
filled at whatever the open gives, never at the stop's price. The product does nothing about it.

**The monthly distribution.** The route's fund pays a distribution every month: on its ex-date the
price opens lower by what is paid (an opening gap, above, that can trigger a stop) and the net
liquidation moves, so a balance read near that day may sit further from the campaign's. Know the
ex-dates; the product does not.

**TWS's daily restart and the weekly login.** TWS restarts itself once a day at the time set in
its configuration, and once a week it asks for a full login. Set the daily restart outside the
regular session: through it the session is lost and replaced (the reconnect, shown on the fake
only). Through the weekly login nothing reconnects until you log in, so the service runs with
`FAILURE:broker` (above) until then: log in before the open on that day.

**What the campaign's approval names** (the review's C9; nothing runs without it):
- the build record (its commit, in `paper-portfolio-1.evidence`) and the session inputs the start
  prints (`PAPER_SESSION_INPUTS`: the runtime config's, the lexicon's, the replay file's and the
  mapping's digests);
- the portfolio mapping's digest (`PORTFOLIO_MAPPING_SHA256`), and that
  `config/paper_portfolio_1.toml` carries `approved = true` with the placeholder approver the merge
  accepted;
- the campaign's balance recorded in the journal's header;
- the runtime config's `max_quote_age_seconds` (the close's limit, judged again before each stop's
  cancel), its cycle cadence (`cadence_seconds`: a part-filled close lacks a stop for the exit's
  life plus up to one cycle) and its `lookup_horizon_seconds`;
- the gateway's caps of the family's terms as the sizer sets them (the committed floor terms block
  anything the sizer did not size), so that they never bind before the rules.

**The first session's evidence** (the review's C10). Every check the first session must measure
that passes is journaled once, naming its idea and its contract:
`PAPER_PORTFOLIO_EVIDENCE_CLOSE_READ` (the close's own quote read, its age measured just after the
check), `PAPER_PORTFOLIO_EVIDENCE_STOP_CANCEL_READ` and `..._STOP_SHRINK_READ` (the stop's read
immediately before its cancel or its shrink, as judged) and `PAPER_PORTFOLIO_EVIDENCE_OPENING_SLACK`
(each frame of an opening against its send deadline, read just after the check). They are kept in
memory at the decision and journaled by that cycle's end, with the paper reports, also when its
reconciliation could not be read or the HALT engaged during it. What is still lost: the records of
a cycle the service did not finish, a crash or a kill between a decision and the end of its cycle.
`python scripts/paper_portfolio_count.py --state-dir <runtime state dir> --evidence` (reads only,
as `--held` does; `--json` for the records) prints them with the events the first session's
package relies on, by idea, in the order they were written.

**When trading in a contract has ended.** Three events end trading in a contract for the rest of
the campaign. *A sale by hand not attributed the same day* (below, "A sale by hand"), *or a fill in
a session the service missed* (an execution that aged out of the day's executions before its next
start): the campaign journal and the broker then disagree, so every placement and amendment in that
contract is refused (`POSITION_DISAGREEMENT`), and nothing in TWS or in the product settles it. Of
the cancels, only a stop's is judged (its check that the exit it makes room for would pass). A
publisher's close attempted in that state still cancels the idea's target; then the stop's check
refuses its cancel, and the stop stays. The sibling of an exit that fills is still cancelled. The
stops already at the broker keep working. Keep the service running while anything is held: it
alerts and keeps its heartbeat, and it places and amends nothing in that contract. *A changed
contract id* (a corporate action, say): the session's start is refused (`ContractChanged`). At a
reconnect of a running service it LOCKS ITSELF OUT (`PORTFOLIO_CONTRACT_CHANGED`, the owner's C12):
no further broker call and no retry; it reads, places, amends and cancels nothing, and keeps its
heartbeat. Nothing but the broker's own one-cancels-all group then cancels the sibling of an exit
that fills. Its alert, "PAPER PORTFOLIO LOCKED OUT: the contract changed", names the contract and
its old and new contract ids. Paper mode refuses `clear-lockout`, so the lockout is never cleared:
inspect that contract's positions and working orders in TWS, then stop the service (a restart is
refused while the broker resolves the new id) and close each idea by hand as below. Once the
service stops there is no service at all: no alert and no heartbeat, only the heartbeat watchdog's
alert. In phase 1, with one route, that ends the whole session. Whatever changed the contract id
may also have changed the orders at the broker: check every order of the experiment in TWS. Close
each idea by hand when you choose, in this order. (1) In TWS, cancel the bot's orders for that idea
(its stop, and its target if it has one) and wait until TWS shows each of them Cancelled. If TWS
shows one of them Filled or partly filled instead, those shares are already sold. (2) At once (the
shares have no stop from the cancels on), sell no more than TWS's position in that contract less
the quantities of the bot's sells still working there for the other ideas (each idea's stop, its
target counted once with it), never the count an alert or the ledger gives. (3) Never place a stop
of your own beside one of the bot's stops (the two could sell the same shares twice). Once no idea
is held in that contract and no order of the experiment works there, stop the service; the count's
result for that contract stays as it was, and only a new campaign, started on a later day with
fresh state directories, trades it again.

**After the campaign.** Every idea flat, no working order of the experiment, the reconciliation
clean; keep the journal, the evidence and the state directory; the count gives the campaign's
result.

### A sale by hand (runbook; DECIDED 94)

Use it when you sell shares of the session's contract yourself in TWS: to complete a close the bot
could not complete (the alert `PORTFOLIO:TARGET_MISSING` after a refused close, say), or because
you choose to. The bot sends nothing for your sale. You tell it which idea the shares came from
(the ATTRIBUTION), the same day; it then records the sale in its ledger and in the campaign
journal, and the count reports that idea as a manual intervention, never among the thirty-six.

**First, find the idea.** `PYTHONPATH=src python scripts/paper_portfolio_count.py --state-dir
<runtime state dir> --held` (reads only) lists each idea held: its id, what it holds, and the
references its stop and target carry (the order reference TWS shows ends with them). Once per
campaign, create the operator queue: `PYTHONPATH=src python scripts/tb_operator.py --config <paper
runtime config> init`.

**Three rules for every hand action** (the review's C9). Set the HALT BEFORE you touch any of the
bot's orders in TWS. Set it only when no sale of the bot is working (no publisher's close or
reduction in flight): under the HALT nothing is read and nothing is cancelled, so the rest of a
close still working is never cancelled at the end of its life; wait for it to end, or for the
alert of its outcome, first. And while the campaign runs no other API client trades this route in
the account: its fills would read as sales by hand.

**The five steps, a partial sale** (you sell part of what one idea holds):

1. *Set the HALT.* Before anything else, and only when no sale of the bot is working:
   `echo "sale by hand" > <runtime state dir>/PAPER_HALT`. Wait for the alert `PAPER_HALT` (the
   next cycle): from then on the service reads nothing and sends nothing.
2. *Reduce that idea's stop AND its target in TWS* by the shares you will sell. Both: one cancels
   the other, but each alone could still sell the old quantity. Touch no other idea's orders.
3. *Sell the shares by hand in TWS* (your own order). Note the execution id TWS reports for the
   fill (a sale filled in parts has one per part).
4. *Queue the attribution, the same day.* `PYTHONPATH=src python scripts/tb_operator.py --config
   <paper runtime config> attribute <idea> <execution id>=<shares> --note "sold by hand in TWS
   under the paper HALT" --confirm "ATTRIBUTE <idea> <execution id>=<shares>"` (a sale filled in
   parts: `<id1>=<n1>,<id2>=<n2>`, the ids sorted, the same in both). It is queued, not applied:
   `history` shows it pending. Only `init`, `list`, `history` and `attribute` run in paper mode,
   and only for this experiment.
5. *Remove the HALT.* Stop the service, remove `PAPER_HALT`, start the service. In its first cycle,
   before it reads any post and before it sends anything, it applies the attribution (the ledger,
   at the broker's price and time), records it in the campaign journal (so the guard's position
   check agrees with the broker again) and checks that the ledger, the journal, the broker's
   position and the remaining stops agree (journal `PAPER_PORTFOLIO_SALE_BY_HAND_SETTLED`, the
   four side by side). New exposure stays halted until they do.

**A full sale** (you sell everything one idea holds): the same five steps, with step 2 cancelling
that idea's stop and target, and step 3 selling all it holds. The idea is then flat in the ledger.

**If you do not have the execution id under the HALT**, do step 5 without step 4: the first cycle
sees your sale and alerts "Sale by hand not settled" (`PORTFOLIO:SALE_BY_HAND`) with the exact
command for each idea it may be, naming each idea's stop and target. Nothing is sent meanwhile
(the guard refuses every order while the campaign journal implies more than the broker holds) and
new exposure stays halted. Type the command for the idea you sold; the next cycle applies it.

**What the service says.** "Sale by hand not settled" holds new exposure from the moment the
service sees a sale that is not the bot's own in its contract until it is attributed and the four
agree; it says whether the attribution is not queued, queued and not applied, or refused (with the
reasons), and gives the command. An attribution is applied only once the idea's stop and target,
as the broker lists them, sell no more than the idea will keep: until then nothing in the queue is
applied, and "Operator queue not applied in paper mode" says which order to reduce, or cancel, to
how much. "Working sales exceed the position" (`PORTFOLIO:SELLS_EXCEED_POSITION`), checked every
cycle the service runs, holds new exposure whenever the session's stops and targets and its exits
could sell more than the broker holds (an idea's stop and target counted once only when the
broker lists them in one group of one-cancels-all with block, otherwise each in full): it names
each order, how much to reduce or which to cancel in TWS, and whether the bot resized one. Under
the HALT nothing is read, so all three come in the first cycle after it.

**The same day.** The broker reports an execution on its own day only. The next day the attribution
is refused (`EXECUTION_NOT_AT_BROKER`) and nothing settles it: the ledger keeps those shares, every
idea held in the contract is shown as not counted, new exposure stays halted, and the guard refuses
every order of the session (the stops' amendments and the publisher's closes too; the stops at the
broker still protect). The way out is a new campaign: flatten the contract by hand (cancel the
session's orders, sell what is held), then on a later day start with a fresh runtime state
directory and a fresh campaign journal (`scripts/ibkr_paper_init_journal.py`); the old campaign's
count stays as it was.

**Three wrong orders, and what they cost.**

- *Selling before reducing the stop and the target.* Until you reduce them, they still cover the
  shares you sold: if one triggers in that window it sells shares the idea no longer holds (out of
  another idea's shares, or the account goes short). Without the HALT the next cycle alerts
  "Working sales exceed the position" and holds new exposure; under the HALT nothing is read:
  reduce them at once. If you attribute the sale without reducing them, the attribution waits:
  the queue's alert names the stop and the target and the quantity to set, and new exposure stays
  halted until you reduce them in TWS; the next cycle then applies it.
- *Reducing the stop and forgetting the target.* The target alone still covers the shares sold: if
  the price reaches it, it sells them (and cancels its stop). In the first cycle after the HALT
  the attribution waits, the queue's alert names the target and the quantity to set, and new
  exposure is held; once you reduce the target in TWS the next cycle applies the attribution.
- *Reducing both and selling with the service running (no HALT).* If a cycle runs between your
  reduction and your sale, the bot sizes the stop and target back to its ledger, which still holds
  the shares; after your sale they cover more than is held, as in the first case, and the alert
  says "resized by the bot from ... to ...". Set the HALT first, always.

**Not covered.** A PURCHASE by hand in the contract: no idea can be allotted it; new exposure stays
halted and the guard refuses every order of the session; the way out is the new campaign above. A
sale by hand in a contract the experiment does not hold: its attribution to an idea is refused and
the session does not see it (it reads its own contract only); it is outside the campaign. An
attribution to the WRONG idea waits while that idea's stop or target still sells more than it
would keep; if you then reduce that idea's orders too, as the alert asks, it passes every check:
it is applied and cannot be undone (the same execution and idea are refused a second time, and the
execution's shares are used up). Both ideas' ledgers are then wrong while their sum agrees with the
broker; the bot sizes each idea's stop and target to its wrong ledger in its next cycle; the count
reports the idea you named as the manual intervention and the one you sold as if nothing happened.
