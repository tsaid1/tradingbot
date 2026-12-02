# IBKR paper order mode (`tradingbot.ibkr_orders`)

**Status: built and tested offline only. No order of any kind is authorized.** Running it needs the
owner's explicit, separate authorization of one bounded experiment and an independent safety review
(AGENTS.md rule 1).

| Module | SDK? | Purpose |
|---|---|---|
| `caps.py` | no | `PAPER_TEST_1`, `PAPER_TEST_2`, `PAPER_TEST_3`: the experiment caps, as code constants |
| `conditions.py` | no | paper-test-3: the index trigger, the wire condition and the echo as plain records; `index_exit_spec`, `echo_differences` |
| `config.py` | no | `load_order_config`: the read-only config plus the hand-written `orders` entry |
| `guard.py` | no | `order_guard(order, ctx) -> ALLOW / Refusal(reason)`: pure, no I/O |
| `counter.py` | no | durable, fsync'd, `flock`ed, hash-chained submission journal; `init_journal` |
| `mapping.py`, `timefmt.py`, `records.py` | no | status mapping, broker times, plain records and errors |
| `broker.py` | no | `IbkrPaperBroker`: the execution core's `Broker` protocol |
| `session.py` | **yes** | `PaperOrderSession(IbkrSession)`, `_OrderClient`, `_OrderGuardedConnection` |
| `experiment.py` | **yes** | the staged experiments and their stage plans (`scripts/ibkr_paper_experiment.py`) |
| `index_orders.py` | **yes** | paper-test-3: the SDK order with its price condition and group (`sdk_order`, `place_request`); the echo read back (`read_echo`) |
| `paper_test_3.py` | **yes** | paper-test-3's stages and its abort (plan in `experiment.py`) |
| `tlt_plan.py` | no | the repeatable TLT session: its fixed probe menu, its limits, the plan rules |
| `tlt_session.py` | **yes** | the repeatable TLT session: its two checks, its probes, its abort, its evidence |

The read-only `IbkrSession` is unchanged and still cannot send an order message. The order code
lives in this separate package; the read-only package's AST test still forbids order names there.

## What is disabled by default, and what would have to be true for one order to be sent

An order frame is a PLACE_ORDER (place, bracket child, amendment: id 3) or a CANCEL_ORDER (id 4).
Global cancel (58), option exercise (21), configuration update (109) and financial-advisor writes
(18, 19) are refused on every path. On the shipped tree, with nothing written by hand, **no path
below can send one**.

| Way an order frame could reach the wire | Shipped default | What must ALL be true to send one | Tests that pin it |
|---|---|---|---|
| The runtime service (`scripts/run_service.py`, `tb_operator.py`, the watchdog, the dashboard) | No order path at all: `mode = "mock"` or `"shadow"` only (shadow reads real quotes through the read-only adapter; orders and fills stay simulated), the SimBroker | Impossible: the runtime accepts only those two simulated modes, has no key that selects a broker, never imports `tradingbot.ibkr_orders`, and `build_service` builds only `SimBroker` | `test_the_runtime_accepts_only_its_simulated_modes`, `test_the_runtime_config_has_no_key_that_selects_another_broker`, `test_the_runtime_builds_the_simulated_broker_only`, `test_runtime_execution_core_and_read_only_adapter_do_not_load_the_order_package` |
| The read-only adapter (`IbkrSession`, `ibkr_paper_check.py`, `ibkr_contract_discovery.py`, dashboard page 7) | Cannot: ids 3 and 4 are not in its deny-by-default allowlist, the order methods are denied | Impossible: the allowlist is exactly the 12 reviewed reads, unchanged by the merge | `test_read_only_allowlist_is_exactly_the_reviewed_read_set`, `test_read_only_allowlist_by_message_id_with_the_sdk`, `test_read_only_session_still_cannot_send_any_order_message` |
| Any other module importing the order package | None does | Only `tradingbot.ibkr_orders` and the two `scripts/ibkr_paper_*` scripts import it; no shipped file names it otherwise | `test_only_the_order_package_and_its_two_scripts_import_it`, `test_no_shipped_non_test_file_names_the_order_package_dynamically` |
| `scripts/ibkr_paper_init_journal.py` | Never sends | Offline: opens no socket | `test_init_script_is_offline_and_runs_once` |
| `scripts/ibkr_paper_experiment.py` without a stage | Does nothing | One explicit stage argument; no flag skips or repeats a stage | `test_the_script_does_nothing_without_one_explicit_stage`, `test_the_script_has_no_flag_to_skip_or_repeat` |
| `PaperOrderSession._send_place` (stage 2 bracket; stage 3 entry, stop, amendment, close) | Unreachable | 1. a private `~/.config/tradingbot/ibkr/paper_orders.toml` (mode 0600, owner-only) written by hand with `orders = "paper-test-1"` (the repo ships none and no template); 2. `state_dir` an existing private directory; 3. the journal created by hand with the init script; 4. paper port, loopback, a `D…` account, `tradingMode=p` and a listener owned by `tws_os_user`; 5. TWS's own `managedAccounts` exactly that account; 6. TWS reports Read-Only API **OFF**, localhost-only ON, the configured port; 7. the TLT contract pinned; 8. the stage's preconditions (the previous stage passed, this one never passed, the journal at the stage's starting count; stage 1 passed only on a LIVE or DELAYED quote with a bid and an ask, and stage 3 only after a LIVE one; stages 2 and 3 not after 15:00 New York and only with 60 minutes of today's liquid hours left, in a region time zone); 9. `order_guard` ALLOW on every cap, the clock (liquid hours in a region time zone only; a fixed-offset zone such as `EST` is refused) and the position cross-check; for the stage-3 entry, the price checked is the stated entry, the ask plus the owner's `stage3_entry_allowance_ticks` (0 to 5, private config only); 10. the journal line fsync'd; 11. a one-shot permit for exactly those bytes, re-checked at the wire | `test_no_orders_entry_no_state_dir_or_no_journal_means_no_order_capability`, `test_the_repo_ships_no_order_config_and_no_template_that_works_as_is`, `test_the_default_order_config_path_is_private_and_absent_by_default`, `test_order_session_needs_a_loaded_order_config`, `test_deleting_the_journal_never_gives_a_fresh_budget`, `test_order_mode_refuses_unless_read_only_is_explicitly_off`, `test_every_stage_refuses_without_its_predecessor`, `test_a_failed_stage_that_submitted_cannot_run_again`, `test_stage3_refuses_without_a_live_quote_in_stage1`, `test_stage3_refuses_when_the_journal_is_not_at_two`, `test_stage1_fails_and_stays_repeatable_without_a_live_or_delayed_quote`, `test_a_fixed_offset_time_zone_is_refused`, `test_the_stage3_entry_allowance_is_a_strict_integer_under_the_ceiling`, `test_the_repo_ships_no_stage3_entry_allowance_value`, the guard and wire tests below |
| `PaperOrderSession._send_cancel` (the core's cancels, stage 2, `abort`, a partial bracket's parent cancel) | Unreachable | Items 1, 2 and 4 to 7 above (a READY order session); an own, non-final order of this client; a one-shot permit. `abort` cancels a protective stop (or its parent) only when the position read and the experiment's own fills agree on flat. Never counted; works with the journal unknown | `test_abort_cancels_only_this_clients_orders_by_id`, `test_abort_never_cancels_the_stop_of_a_held_or_disputed_share`, `test_what_counts_toward_the_cap` |
| Direct SDK calls (`placeOrder`, `cancelOrder`, `placeOrderProtoBuf`, `sendMsg`, a replayed frame, global cancel) | Refused | Impossible without a permit; the text-framed and global paths are denied | `test_denied_methods_raise_and_send_nothing`, `test_direct_sends_without_a_guard_permit_never_reach_the_wire`, `test_object_graph_of_order_session_reaches_no_unguarded_order_send` |
| The funded (live) account | Unreachable | Impossible: the config accepts only a `D…` paper id on a paper port, and TWS's own account list must be exactly that id (a live login reports `U…`) | `test_only_a_paper_account_id_can_be_configured`, `test_non_paper_accounts_refused_in_order_mode`, `test_live_ports_refused_in_order_mode`, `test_the_broker_account_list_must_be_exactly_the_paper_account` |
| Another program on the Mac while Read-Only API is OFF | The owner's standing TWS setting is Read-Only API ON | Out of scope for this code: the owner turns Read-Only OFF only for stages 1 to 3 and back ON afterwards | runbook below |

Order execution stays separate from merging: merging this code changes nothing above. One order
needs every hand-written item in the `_send_place` row **and** the owner running one stage command.

## Safety model

1. **Enabling.** Order mode exists only when `PaperOrderSession` is given a `PaperOrderConfig`
   loaded from the private file **and** that file says `orders = "paper-test-1"`, a key of
   `caps.EXPERIMENTS`. There is no default, no environment variable and no flag; the package
   contains no `os.environ`/`getenv` (AST test). The session also refuses a config whose caps
   object is not the one in the registry.
2. **Every read-only check still runs first**: config file safety, paper port (7497/4002), paper
   account, loopback host, jts.ini `tradingMode=p`, listener owned by `tws_os_user`, server version,
   the identity gate.
3. **Order-mode config read** (never a write): `readOnlyApi` present and **False**,
   `allowLocalhostOnly` present and True, `socketPort` equal to the configured port. Anything else
   raises `OrderModeSettingRefused` and disconnects before any order. A later differing config
   response poisons the session (inherited).
4. **One contract.** After READY the session resolves TLT/STK/SMART/USD (primary NASDAQ) itself and
   pins its conId, min tick, time zone and liquid hours. It then takes its position baseline:
   the executions known so far, then the position read.
4a. **Ways to construct an order-capable session.** Exactly one:
   `PaperOrderSession(load_order_config(path), <named timeouts>)`. The constructor takes no
   `preflight=`, `clock=` or `**kwargs`; `run_preflight` always runs and the clock is the wall
   clock. `PaperOrderConfig` objects not issued by `load_order_config` are refused, and the
   dict validator is private. A structural test asserts that no public callable in
   `ibkr_orders` accepts a parameter that replaces or skips the local checks, the identity gate,
   the config read, the guard, the counter or the clock. Offline tests reach the two local seams
   only through a test-only subclass in `tests/_ibkr_paper_testing.py`.
5. **Path to the wire.** `_send_place` is the only path to a PLACE_ORDER frame. Under the session
   lock it runs `order_guard` immediately before the send, appends and fsyncs the submission to the
   journal, issues a one-shot permit for exactly those protobuf bytes, then calls the SDK. The
   guarded connection passes PLACE_ORDER and CANCEL_ORDER only when they are protobuf-framed and
   match an unused permit. It then re-checks the decoded order against the caps: account, conId,
   type, TIF, quantity, explicit `outsideRth=false` and `transmit`, no attached orders, and every
   other field equal to the SDK default. Replaying permitted bytes, or calling
   `placeOrderProtoBuf`, `sendMsgProtoBuf` or `sendMsg` directly, sends nothing (tests).
6. **Poisoning.** An `openOrder`, `execDetails` or `completedOrder` naming another account poisons
   and disconnects the session. `orderStatus` and `commissionAndFeesReport` carry no account. A
   status is applied only to this client id's own orders.
7. **Residual.** This is an in-process filter. With Read-Only API OFF it is the control: code
   that uses `gc`, module globals, `ctypes` or its own socket is out of scope (merge review). The
   live account is kept out by the independent paper-identity checks, not by this filter.

## The caps (`caps.py`, enforced in `guard.py`, re-checked at the wire)

TLT only, STK, USD, the session-resolved conId. Long only. At most 1 share per order and at most
1 share net, counting working buys. At most 150 USD per order (quantity × limit or stop). Order
types LMT and STP only (MKT refused separately). **A BUY must be a limit order** (a buy stop
becomes a market order when triggered: `BUY_NOT_LIMIT`); a stop is allowed only as a SELL that
protects a bracketed BUY or reduces a held long (`STOP_NOT_PROTECTIVE` otherwise). TIF DAY. `outsideRth` false, and the clock must be
inside the broker-reported liquid hours. Prices must be on the min tick; an off-tick price is
refused, never rounded. A SELL is allowed only in two cases:

- as a protective child no larger than its BUY parent;
- to reduce a long, and never for more than the position less other working sells (one-cancels-
  other siblings count once; a PendingCancel or Inactive order still counts).

**Which position.** Two figures: (a) the broker's position read and (b) the experiment's own
position, derived from the broker's executions that belong to the experiment (an `orderRef` with
the experiment prefix, or this client's order ids in the journal or placed in this session):
today's, read with `reqExecutions` at connect and again before the first submission of every
session, plus every execution received live; for an order this session placed, the larger of its
execution total and its `orderStatus` filled quantity, since either can arrive first. It never
starts from the position read, so a read that lags across a restart is caught. It assumes the
account holds no TLT outside the experiment (otherwise every order is refused). The guard uses the more cautious of the two (the larger for a BUY, the
smaller for a SELL) and, when they differ, refuses everything with `POSITION_DISAGREEMENT` until
they agree again. A failed read is `POSITION_UNKNOWN`. The comparison made at connect is kept as
`position_check`.

**Exits never remove protection for a refused close.** Before the binding cancels or shrinks a
protective SELL stop (the execution core does this before sending a close), it runs the guard on
a closing SELL LMT for what is held (`dry_check_exit`). The price is the binding's own
**estimate** of the core's exit limit: the core prices the close first; the binding then takes a
**new** quote and prices it the same way. By default that is the bid less the policy collar,
snapped up to the tick (`exit_collar_pct` = `MockPolicy.max_price_deviation_pct`); stage 3 uses
the owner's touch price instead (`exit_at_touch=True` with the core's `exit_price_policy="TOUCH"`:
the fresh bid itself, snapped up). It is never the stop price, but it is not the core's number
either, and the core sends its own limit. The
other inputs are those of the send (fresh position, own fills, working orders without the stop,
the count), with the stop assumed gone, and the liquid-hours rule is judged at now +
`EXIT_HOURS_MARGIN_SECONDS` (60 s, `session.py`), so no stop is cancelled when the close could land
outside liquid hours. A binding with neither a collar nor the touch, or a quote that is missing,
malformed or (strict quotes) UNAVAILABLE, cancels
or shrinks no stop while anything is held. If that is refused, nothing is cancelled and the core sees a
cancel failure (`EXIT_WOULD_BE_REFUSED`), so the exit is not netted and the stop stays. If the
real close is nevertheless refused or fails (nothing sent) after the stop was cancelled, the
binding raises `ProtectionLost` ("POSITION_OPEN_PROTECTION_ABSENT", a `BrokerError`). The core
records it as a submit error with that text, and its next `sync` raises `UNPROTECTED_POSITION`;
stage 3 calls `sync` at once and stops.

**Residual.** The dry check cannot see the future. If the market falls between the core pricing the
exit and the send, the stop is already cancelled and the closing limit (priced off the earlier
bid) may rest unfilled: one share is then held with no stop while that limit works. Stage 3
bounds that: the core cancels the limit after `CLOSE_WAIT_SECONDS` (10 s), confirms the cancel at
the broker and places the stop again (see "Stage 3: the close" below).

**Which working orders.** Every row of the broker's open-orders answer whatever its status, plus
every order this session sent that is not final and not rejected even if no view shows it yet
(`SENT_NOT_VISIBLE`, an acknowledgement lost included), plus, after a restart, every journal
submission of an earlier session with no terminal evidence: a final status, a completed-orders row
(by order id or reference), executions covering its quantity, or absence from every lookup once
it is older than `JOURNAL_SETTLE_SECONDS` (120 s). So a second SELL is refused while an earlier
SELL is possibly live, and a second BUY likewise; a confirmed cancel frees it.

The cap is **9 submissions** (`caps.py`, `max_submissions`): every PLACE_ORDER frame counts, and
nothing else.

| Event | Counts | Why |
|---|---|---|
| Entry (BUY LMT), alone or as a bracket parent | 1 | a PLACE_ORDER frame |
| Protective child (SELL STP) of a bracket | 1 | its own PLACE_ORDER frame |
| Amendment (stop raise, price or quantity change) | 1 | re-placed under the same id |
| Closing SELL LMT | 1 | a PLACE_ORDER frame |
| The protective SELL STP placed again after an unfilled closing limit was cancelled (stage 3) | 1 | a NEW order (new id, new ref `<entry>.STP<n>`, no parent), its own PLACE_ORDER frame; not an amendment |
| An order the broker rejects, or never acknowledges | 1 | it was sent; it is never resent |
| Cancel (by the core, by stage 2, by `abort`, a partial bracket's parent cancel) | 0 | a CANCEL_ORDER frame only reduces risk; possible after the cap |
| A guard refusal, or any failure before the send | 0 | nothing was sent |

The journal line is fsync'd **before** the frame is sent, so a crash after the append counts the
order even if it never left. A bracket is checked whole: if it does not fit the rest of the budget,
nothing of it is sent (`SUBMISSION_CAP`); once 9 are used, every placement is
`EXPERIMENT_FINISHED`.

| Stage | Submissions | Starts from | Ends at |
|---|---|---|---|
| 0 `stage0-refusal` | 0 | 0 | 0 |
| 1 `stage1-lookups` | 0 | 0 | 0 |
| 2 `stage2-unfillable-bracket` | 2 (BUY LMT parent + SELL STP child) | 0 | 2 |
| 3 `stage3-lifecycle` | at most 7: entry + stop = 2, one stop raise = 1, then per close attempt (at most 2) the closing limit = 1 and, if it did not fill, the stop placed again = 1; every cancel = 0. A pass uses 4 (first close fills) or 6 (second close fills) | 2 | 6 or 8 on a pass; at most 9 |
| `abort` | 0 (cancels only) | any | unchanged |

Pinned by `test_what_counts_toward_the_cap`, `test_a_partial_bracket_counts_both_orders_and_its_parent_cancel_counts_nothing`,
`test_a_bracket_that_does_not_fit_the_remaining_budget_sends_nothing`,
`test_full_lifecycle_within_the_submission_cap` (2, 3, 4),
`test_stages_0_to_3_then_nothing_more` (stage 3 steps 4, 5, 6),
`test_the_first_close_does_not_fill_and_the_second_does` (8),
`test_neither_close_fills_the_share_is_held_and_the_stop_confirmed` (9),
`test_an_unfilled_close_is_cancelled_and_the_stop_placed_again_as_one_new_order`,
`test_stage_names_and_per_stage_budget_are_the_runbooks` and
`test_submission_arithmetic_is_exactly_the_cap`.

Refusal reasons (`RefusalReason`):

- budget: `EXPERIMENT_FINISHED`, `SUBMISSION_CAP` (a whole bracket must fit before anything is
  sent), `SUBMISSION_COUNT_UNKNOWN` (missing, mismatched or broken journal), and
  `SUBMISSION_COUNT_MISMATCH` (the broker shows more orders of the experiment than the journal);
- identity: `WRONG_ACCOUNT`, `WRONG_SYMBOL`, `WRONG_SEC_TYPE`, `WRONG_CURRENCY`,
  `WRONG_CONTRACT_ID`, `ORDER_REF_MISSING`;
- order shape: `MARKET_ORDER`, `ORDER_TYPE_NOT_ALLOWED`, `TIF_NOT_ALLOWED`, `OUTSIDE_RTH_FLAG`,
  `BAD_SIDE`, `QUANTITY_INVALID`, `ORDER_QUANTITY_CAP`, `PRICE_INVALID`, `OFF_TICK_PRICE`,
  `TICK_UNKNOWN`, `NOTIONAL_CAP`, `BUY_NOT_LIMIT`, `STOP_NOT_PROTECTIVE`;
- clock and hours: `OUTSIDE_LIQUID_HOURS`, `LIQUID_HOURS_UNKNOWN`, `CLOCK_NOT_AWARE`;
- position: `POSITION_UNKNOWN`, `POSITION_DISAGREEMENT`, `SHORT_POSITION_PRESENT`, `POSITION_CAP`, `SHORT_SALE`,
  `SELL_EXCEEDS_POSITION`, `CHILD_INVALID`, `MODIFICATION_INVALID` (an amendment may change only
  price or quantity).

### The submission journal (`counter.py`)

`<state_dir>/ibkr_paper_orders/paper-test-1.submissions`, plus the head anchor
`paper-test-1.submissions.head`. One canonical-JSON object per line:

| Line | Fields |
|---|---|
| 0, header | `seq`=0, `type`="header", `version`=2, `experiment`, `account_masked`, `created_at`, `caps_digest` (SHA-256 of the code caps), `prev` (64 zeros), `hash` |
| n ≥ 1, one per `placeOrder` | `seq`=n, `type`="submission", `experiment`, `order_id`, `parent_id`, `order_ref` (the wire ref, with prefix), `kind` (SINGLE / PARENT / CHILD / MODIFY), `action`, `quantity`, `order_type`, `limit_price`, `stop_price`, `at`, `prev` (the previous line's `hash`), `hash` |

`hash` is the SHA-256 of the line's canonical JSON without `hash`. The head file holds the last
`{seq, hash}` and is rewritten atomically after each append (it may trail by one after a crash,
which is accepted). The used count is the number of submission lines.

- **The session never creates the journal.** The owner creates it once with
  `python scripts/ibkr_paper_init_journal.py` (offline: it opens no socket; it refuses if a journal
  exists). A missing journal, a header that does not match the experiment, the masked account and
  the caps digest, a break in the sequence or the chain, a torn line, or a journal that does not
  reach its head anchor (lines cut off the end) makes the count unknown: everything is refused
  with `SUBMISSION_COUNT_UNKNOWN`, never a fresh budget. The session still connects then, so
  cancels (and `abort`) stay possible.
- **Second source.** Every order of the experiment carries the prefix `paper-test-1:` in
  `orderRef` before the execution core's own reference; the session strips it in every lookup,
  so lookups by reference are unchanged. Before the first submission of every session (a restart
  is a new session) it counts the distinct orders with that prefix in open orders (every client),
  executions and completed orders, and uses the larger of that count and the journal's; if the
  broker shows more, it refuses (`SUBMISSION_COUNT_MISMATCH`).
- **What still cannot be prevented.** Replacing the journal and its head file together (or
  deleting both and initialising again) resets the budget. The broker-side count catches that
  only while the day's orders of the experiment are still visible in the broker's lookups (the
  same day at IBKR); after that it is silent, and nothing in software can tell. The owner controls the
  state directory (`state_dir` in the private config); keep it outside Dropbox and do not delete
  it during the experiment.
- A second process cannot open the journal (`flock`). New order ids always come from
  `reqIds`/`nextValidId` and sit above every id in the journal.

## Broker mapping (`IbkrPaperBroker`)

- **`submit`.** The parent goes with `transmit=False` and the last child with `transmit=True`,
  children with `parentId` (an OCA group when there are two). It returns snapshots only once every
  order of the bracket has an acknowledgement. Errors map as follows:
  - a guard refusal, or any failure before anything was sent: `BrokerError` (definite; the
    coordinator never resends);
  - no acknowledgement in `ack_timeout`, or a send failure (SDK code 512): `AckLost`, never retried;
  - a broker rejection (error callback before any status): `REJECTED` snapshots.
  Whether anything was sent is decided from the journal count, not from the exception type.
- **Partial bracket.** After the last order is transmitted, the session waits for every id of the
  bracket. It declares a partial bracket when the parent was acknowledged (or a child rejected) and
  a child is rejected or unacknowledged, or when a refusal or exception stopped the bracket after
  the parent was sent. It then sends a cancel for the parent and raises `PartialBracket`, a subclass
  of `AckLost`. The coordinator journals `ACK_LOST`, never `ACK`, and adopts what the lookup
  finds: a cancelled entry, or a filled entry with a missing stop, which gives
  `UNPROTECTED_POSITION`.
- **Price conditions** (main's optional `ConditionalOrders`): `supports_price_conditions()` is
  False, so the core sends no reference-triggered order here, and `submit` refuses an
  `OrderIntent` with a `condition` (`PRICE_CONDITION_NOT_SUPPORTED`, nothing sent). There is no
  `reconnect` (`ReconnectableBroker`): a dropped session is a new process and a new session.
- **`modify`.** Re-places under the original id (counts as a submission). It succeeds only when an
  `openOrder` echo shows the new values. An error gives `BrokerError` (the original stands); a
  timeout gives `AckLost`.
- **`cancel`** goes through `cancelOrder` for this client's order. The status is PendingCancel until
  error 202 or a Cancelled status arrives. Errors 161, 10147 and 10148 on a non-terminal order give
  `BrokerError`.
- **Statuses.** The statuses are PendingSubmit, ApiPending, PreSubmitted, Submitted (PartiallyFilled
  when filled > 0 and remaining > 0), PendingCancel, Filled, Cancelled, ApiCancelled and Inactive.
  A rejection arrives through `error`. Final states (Filled, Cancelled, ApiCancelled, Rejected)
  are sticky: a late Submitted after Filled is ignored. **Inactive is not final at IBKR** (an
  inactive order may be rejected, or merely held and later active): it still counts as a working
  order for netting and the position cap, `cancel` acts on it, a later Submitted applies, and only
  an explicit rejection error makes it Rejected. It reaches the execution core as `UNKNOWN` with
  reason `IBKR_INACTIVE` (the core lists INACTIVE among its terminal statuses and records it as
  rejected), so the intent stays unresolved and protection unconfirmed. Filled quantity only grows. An execution is recorded once per execId.
- **Quotes** come from the stream-first `quote()` with the session's own quality; DELAYED and FROZEN
  are never upgraded. With `strict_quotes=True` (stage 3) the attempt is mapped by the shadow
  mode's own `execution.shadow_quotes.map_snapshot`: each side's age is measured on the adapter's
  monotonic clock (its initial image or latest value change), `bid_at` / `ask_at` are that age
  subtracted (rounded up) from a wall time taken before the read, or from the caller's
  `set_reference_time` when earlier (stage 3 sets it for its own reads and immediately before
  the entry, so the core's `now` is never earlier; for an exit in touch mode the core measures the
  age on its clock read after the quote returned), and `received_at` is the OLDER side. A side without a live
  tick time, a missing, placeholder or off-tick side, or a halt makes the side absent or the whole
  quote UNAVAILABLE, so the quote is never fresher or more live than the adapter judged it.
- **Positions, orders and fills** carry the conId. The protocol's optional contract fields (broker
  contract id, multiplier, min tick, size increment) are passed when the model defines them. A read
  that fails raises `BrokerError`; it never returns an empty list.

**Lookup horizons** (from the SDK source and docstrings; not verified against a real TWS):

| Lookup | Call | Coverage | Lag |
|---|---|---|---|
| Open orders | `reqAllOpenOrders` | every client and TWS, working orders only | can lag a fresh placement (the session adds its own still-working orders, reason `LOCAL_STATE_NOT_IN_SNAPSHOT`) |
| Executions | `reqExecutions`, account filter | "the past 24 hours" / current day only (SDK docstring); older ones need the TWS Trade Log | — |
| Completed orders | `reqCompletedOrders(apiOnly=True)` | API orders TWS still holds, in practice the current session or day | lag not documented |

## Authorizing and running `paper-test-1`: the staged runbook

Nothing here may run without the owner's explicit authorization of this experiment and the
independent safety review. Every stage is one command, writes one JSON evidence file (masked
account only) to `<state_dir>/ibkr_paper_orders/paper-test-1.evidence/` and stops. A stage refuses
unless the previous stage's evidence exists and passed; a passed stage never repeats; a stage that
submitted never repeats (the journal count must equal the count the stage starts from). There is
no flag to skip or repeat. All stages go through the same session, guard and counter.

**Submission arithmetic:** stage 2 = 2 (BUY LMT parent + SELL STP child) and stage 3 at most 7
(bracket entry 2, one stop amendment 1, then two close attempts of a closing limit 1 plus the
stop placed again 1): 2 + 7 = 9 = the cap (asserted in a test). A clean stage 3 ends at exactly 6
(the first close fills) or 8 (the second does); `STAGE3_PASSED` accepts nothing else.

**Once, before stage 0** (owner, by hand):

1. Close any live TWS. Start the paper TWS as `tws_os_user`, logged in to the paper account.
2. `mkdir -m 700 <state_dir>` (outside Dropbox).
3. Write `~/.config/tradingbot/ibkr/paper_orders.toml`, mode 0600: every key of `paper.toml` plus
   `orders = "paper-test-1"` and `state_dir = "<state_dir>"`. Optionally, the owner's stage-3
   price choice `stage3_entry_allowance_ticks = N` (an integer 0 to 5; the ceiling is
   `MAX_STAGE3_ENTRY_ALLOWANCE_TICKS` in `caps.py`; absent means 0). The repo ships no value.
4. `python scripts/ibkr_paper_init_journal.py` (offline). It prints the journal path.
5. Plan the day: start stage 3 no later than 14:30 ET; the experiment ends flat the same day.
   The script itself refuses to START stage 2 or stage 3 at or after 15:00 New York time
   (`LATEST_START_NEW_YORK`, `experiment.py`): stage 3 holds a share, and stage 2 can leave one
   (an unexpected fill) that must be closed by hand before 16:00. After connecting and before
   any order, stages 2 and 3 also refuse unless TODAY's broker-reported liquid hours (the
   contract's `liquidHours`, the data the guard uses) last at least 60 more minutes
   (`MIN_MINUTES_TO_CLOSE`): an early-close day such as a 13:00 close is caught. If today's end
   cannot be determined (missing or unparseable hours, an unknown time zone, now outside them),
   the stage refuses. The stricter of the two rules applies.
6. **Required before stage 2 and again before stage 3:** run the full test suite locally WITH the
   SDK (`ibapi` installed, `TRADINGBOT_BLOCK_IBAPI` unset) at the exact commit you will run:
   `PYTHONPATH="$PWD/src" python -m pytest tests docs/research/g0_x_probe`. CI has no `ibapi`, so
   it skips every order-path test. Record the commit hash and the passed / skipped counts in a
   file beside the evidence (`<state_dir>/ibkr_paper_orders/paper-test-1.evidence/`). Stage 1
   prints this reminder.

| Stage | Owner does first | Command | Passes when | Count |
|---|---|---|---|---|
| 0 | TWS API settings: **Read-Only API ON**, localhost only ON, socket port = `port` | `python scripts/ibkr_paper_experiment.py stage0-refusal` | order mode refuses (`readOnlyApi=True`) and no order frame was sent | 0 |
| 1 | Turn **Read-Only API OFF**. Nothing else. | `python scripts/ibkr_paper_experiment.py stage1-lookups` | open orders, executions, completed orders and positions all complete; no order frame; the evidence lists which fields the rows carry (order id, `orderRef`, perm id; the account is checked on every row) and the quote labels. **Passes only when** the adapter labels a quote LIVE or DELAYED with a bid and an ask: up to `STAGE1_QUOTE_SAMPLES` (3) bounded samples in a row, each label and reason recorded, passing on the first usable one. Otherwise `STAGE1_QUOTE_NOT_USABLE` ("no order was sent; run stage 1 again"): stage 1 stays repeatable, stage 2 stays blocked | 0 |
| 2 | Check stage 1 evidence. Watch TWS. | `python scripts/ibkr_paper_experiment.py stage2-unfillable-bracket` | one bracket, BUY LMT at 90% of the bid with its SELL STP 1.00 lower, never filled; the parent was not answered before the child was sent; both seen in the read-back; both cancelled, gone from open orders and in completed orders | 2 |
| 3 | Check stage 2 evidence in full and **confirm in the TWS Audit Trail that the parent was held (not transmitted) until the child arrived**. The evidence field `parent_answered_before_child_sent` is one-sided: the child follows the parent by milliseconds, so False proves nothing. | `python scripts/ibkr_paper_experiment.py stage3-lifecycle` | Stage 1 must have recorded a **LIVE** quote (DELAYED no longer qualifies for stage 3). A LIVE quote with both sides at most 3 s old (read again, reads only, for up to 20 s if not); bracket entry filled, a BUY LMT at the **stated entry = the ask + `stage3_entry_allowance_ticks` min ticks** (0 when absent: exactly the ask, e.g. 80.73 for an ask of 80.73; with 3: 80.76). The core sends the stated price itself (the collar only rejects; it adds nothing), every cap (150 USD notional included) applies to it, and the evidence records `entry_price` {ask, allowance_ticks, tick, stated_entry}. With 0, an ask that ticks up before the order is live may leave the entry unfilled (`STAGE3_ENTRY_NOT_FILLED`, 4 of 9 spent); stop confirmed working, one stop raise (+0.10), then the bounded close ("Stage 3: the close" below) filled on attempt 1 or 2, reconciliation clean, exactly 6 or 8 used | 4 or 6 (at most 7) |
| any | — | `python scripts/ibkr_paper_experiment.py abort` | re-reads the position and the experiment's own fills first. Only when they agree on flat: every working order of this client cancelled by its own order id. Otherwise (held, disagreeing or unreadable): no protective stop and no parent of one is cancelled, only this client's other working orders; result `ABORT_STOP_LEFT_WORKING` with the TWS procedure | 0 |

### Stage 3: the close (owner's decision, 13 November 2026)

"For the closing sell limit, use the fresh executable bid as the initial price rather than
automatically applying a 1% downward haircut. If it doesn't fill, use bounded cancellation and
broker-state reconciliation. Preserve protection until flat. Never submit another exit while the
previous order's outcome is unknown."

Wiring (`experiment.py` `_stage3`): `ExecutionConfig(exit_price_policy="TOUCH",
exit_validity_seconds=CLOSE_WAIT_SECONDS, accepted_quote_qualities={LIVE})`,
`MockPolicy(max_quote_age_seconds=3)`, `IbkrPaperBroker(exit_at_touch=True, strict_quotes=True)`.

At most `STAGE3_CLOSE_ATTEMPTS` (2) attempts. Each attempt, in order:

1. **Quote, reads only.** A LIVE quote with a positive bid and ask (bid not above ask) and both
   sides at most 3 s old, measured from the read's reference time. A read that is not usable is
   repeated for up to `QUOTE_RETRY_SECONDS` (20 s). None: no closing limit is sent, the stop is
   left as it is, `STAGE3_CLOSE_NO_QUOTE`. (The entry has the same rule; `STAGE3_NO_USABLE_QUOTE`,
   nothing sent, stage 3 may run again.)
2. **The core's CLOSE.** It reads its own quote (again LIVE, older side at most 3 s, the age
   measured on the service clock read after the quote returned). Without a usable one nothing is
   cancelled or sent (`STAGE3_CLOSE_REFUSED`, `EXIT_WITHOUT_QUOTE`, the stop untouched). It
   records the intent. The stop is then cancelled to make room for the close: in practice by
   `_maintain_protection` in the netting's first `sync` (the exit is now committed, so the cover is
   0), after the binding's dry check; the netting's own confirming cancel then finds it gone or
   confirms it. The core re-reads (fills, position, working orders, the account-wide exit check).
   **Then it reads the quote again and prices the limit from that read** (`_price_after_netting`):
   a SELL 1 LMT DAY at that bid, snapped up to the tick, from the first usable read within
   `EXIT_REQUOTE_SECONDS` (3 s, one read every 0.25 s, at least one); the intent's limit becomes
   the price sent (`EXIT_PRICED_AFTER_NETTING`, before and sent prices journaled). None usable:
   nothing is sent, the intent ends REFUSED with `EXIT_WITHOUT_QUOTE`, `AFTER_NETTING`, and the stop
   is placed again (step 4). Otherwise the closing limit is sent (one submission). A close refused
   or failed with nothing sent after the stop's cancel (the binding's `ProtectionLost`), or
   rejected by the broker, also gets its stop back (step 4); stage 3 then ends
   `STAGE3_PROTECTION_LOST` or `STAGE3_CLOSE_REFUSED`, stating the stop as read. A send whose
   acknowledgement is lost is looked up by its ref at once: if the broker shows the order it is
   adopted and the attempt goes on normally (steps 3 to 5); only if it cannot be found does the
   stage end at once `STAGE3_CLOSE_OUTCOME_UNKNOWN`, with nothing placed again.
3. **Wait, reads only.** `sync` every second. Filled: reconcile and finish. Once the limit has
   worked `CLOSE_WAIT_SECONDS` (10 s) since it was sent, the core's `sync` cancels it and confirms
   the cancel (`EXIT_EXPIRY_CANCEL_REQUESTED`, `EXIT_EXPIRED_CANCEL_CONFIRMED`; up to 10 reads 1 s
   apart). A fill that beat the cancel is applied: flat, nothing more is placed.
4. **Cancelled unfilled.** In the same `sync` the intent ends CANCELLED with
   `EXIT_UNFILLED_CANCELLED`. **For every exit that ended without flattening the idea after the
   stop was cancelled for it** (cancelled unfilled, rejected, refused or failed with nothing sent;
   journal `EXIT_STOP_CANCELLED`) the core places the protective stop **again**: a NEW SELL 1 STP
   DAY, no parent, at the ledger's (raised) stop price, under the ref `<entry ref>.STP<n>` that
   becomes the idea's stop (one submission, once per exit, never resent). It is placed only when
   reads made then show the old stop cancelled, no other exit of the idea working, recorded or
   unresolved, no open `EXIT_CANCEL_UNCONFIRMED` or `EXIT_OUTCOME_UNKNOWN` on the idea, and the
   broker position less every working sell covers it. Never after an exit whose final state is
   FILLED, and never while the broker reports any exit of the idea filled beyond the fills the
   ledger has applied for it (its executions have not caught up: `EXIT_FILLS_NOT_APPLIED` stays
   open, nothing is placed, and it resolves only when the executions are applied or the idea is
   flat). Its size is the smallest of the ledger quantity, the broker position less working sells,
   and what the idea held before the exit less what the exit's own status reports filled; none is
   placed when that is zero or less. It uses the ledger's stop price at that moment: a stop raise
   that arrives while the closing limit works is rejected (`MODIFY_NOT_CONFIRMED`, there is no
   stop to amend), so the stop placed again carries the price before that raise.
   `_maintain_protection` then confirms it like any stop. The script waits (reads only, up to `PROTECTION_SETTLE_SECONDS`, 15 s) until the core
   reports it CONFIRMED **and** the open-orders read shows it working. Only then may the next
   attempt start. Not confirmed: `STAGE3_PROTECTION_NOT_RESTORED` (the share may be unprotected).
5. **Cancel not confirmed or outcome unknown** (the limit still working after
   `CLOSE_WAIT_SECONDS` + `CLOSE_SETTLE_SECONDS`, or not visible without a completed-orders row):
   nothing more is sent, no stop is placed again (the limit still counts as a live exit),
   `EXIT_CANCEL_UNCONFIRMED` stays open and `STAGE3_CLOSE_OUTCOME_UNKNOWN` is reported. The core
   asks the cancel again at any later `sync` and resolves the intent only on broker evidence; in
   this mode it never resends an exit of unknown outcome (`EXIT_OUTCOME_UNKNOWN`), and a new CLOSE
   is refused (`EXIT_NOT_NETTED`) while an earlier one is recorded, unresolved or not confirmed
   cancelled.

After the last unfilled attempt the share is held with the stop placed again and confirmed:
`STAGE3_CLOSE_NOT_FILLED`, whose message states the stop's status as read.

The evidence records, per attempt (`close_attempts`): every quote read before it (bid, ask, each
side's age, label, problems, usable), the core's own reads during the CLOSE (`core_quote_reads`:
the read before the netting, the dry check's estimate, then the read(s) after the netting), the
limit sent and `priced_after_netting` (the price before the netting and the price sent), the
wait, the outcome and reasons, whether the cancel was requested and confirmed, whether the stop
was placed again, the protection, stop ref and stop status after, and the submissions used before
and after.

**When the share has no working stop.** Per close attempt, only from the stop's cancel until the
closing limit fills, or until the stop placed again is acknowledged after the attempt ended
unflat. By construction at most: the stop's cancel (up to `cancel_wait`) and the netting's
confirmation (up to 10 reads 1 s apart), two syncs and the account-wide check, the quote reads
after the netting (at most `EXIT_REQUOTE_SECONDS`, 3 s, plus the last bounded sample), the closing
limit's acknowledgement (up to `ack_timeout`, 5 s), `CLOSE_WAIT_SECONDS` (10 s) plus the next
one-second poll, the limit's cancel and confirmation (as above), and the reads and
acknowledgement of the stop placed again. About 15 s when the broker answers promptly, about a
minute when every confirmation read is needed. When no limit is sent (no quote after the
netting, `ProtectionLost`) or the broker rejects it, the window ends at the stop placed again,
without the 10 s wait. Twice at most. It is **unbounded** (a human acts) only on an abnormal
ending: `STAGE3_CLOSE_OUTCOME_UNKNOWN` (a limit of unknown outcome: no stop beside it, by design),
`STAGE3_PROTECTION_NOT_RESTORED`, an ending whose message says "NO protective stop ... working as
read", or a process or TWS failure inside the window. Three short cases inside the window, each
reported: (a) a close whose acknowledgement is lost and that cannot be found is UNRESOLVED, with the
stop already cancelled, for `settle_seconds` (10 s) before `EXIT_OUTCOME_UNKNOWN` opens; stage 3
reports `STAGE3_CLOSE_OUTCOME_UNKNOWN` at once; (b) a halt file that appears between the netting and
the send leaves the close HALTED with the stop cancelled until the next `sync`, which places the
stop again; (c) a process death between the restored stop's write-ahead row and its request leaves
that row Recorded and never sent: it is never resent, and the next `sync` raises
`UNPROTECTED_POSITION` (a human acts).

After stage 3 (or on any failure): turn Read-Only API back ON, remove the `orders` line, and keep
the evidence directory and journal. If stage 2 reports a fill, follow its printed TWS procedure (below):
sell only if the TWS window shows 1, and run `abort` only once TWS shows 0; stage 3 then never
runs.

**If stage 2 fills** (result `STAGE2_UNEXPECTED_FILL`): stage 2 cancels the parent first and
cancels the child only when the parent is confirmed cancelled with nothing filled. After any
fill it sends no cancel for the protective SELL STP, records what is held and blocks stage 3. The
evidence (`held.stop_status`, `held.stop_working`) and the message report the child's actual
state: the broker may have cancelled it with its parent. The stop counts as working ONLY when its
status is Submitted or PreSubmitted AND it is visible in a completed open-orders read; Inactive,
PendingCancel, an unknown status or a failed read are "NOT working". Then follow the printed
TWS procedure (below): never `abort` while TWS shows 1 and a working stop.

**What the script prints on an abnormal ending, and what the owner does.** Every message is
`<RESULT>: <cause>. Now: <state>. <procedure>`, built from reads only. Before printing, the reads
are retried for up to 15 s (`POSITION_SETTLE_SECONDS`) until the broker's position read agrees
with the experiment's own fills; stage 3 likewise retries a reconciliation that is not clean for
up to 15 s (`RECONCILE_SETTLE_SECONDS`) before failing, so a read that merely lags the closing
fill ends as a PASS. No retry sends an order frame or uses budget.

The **state** line is one of:
- read and fills agree: "this script reads a TLT position of N (the broker's read and the
  experiment's own fills agree)";
- they disagree: "the broker's position read R and the experiment's own fills F disagree: do not
  sell on this script's numbers" (no position is stated as held);
- unreadable: "the broker's position could not be read: do not sell on this script's numbers".
It then says whether a protective stop of this client is working (status) or not ("if TWS shows
1, the share is UNPROTECTED"), whether a closing limit is resting, or that the orders could not
be read.

The **procedure** is the same for every ending that is not a confirmed flat:

> Never sell by hand in TWS while this script is still running. In the TWS window: (1) open the Trades panel: if it already shows a TLT sale of this experiment
> today, skip step (3); (2) cancel a resting TLT closing limit only if you can see it working
> there, never the stop. While any TLT closing limit of this experiment shows working or
> PendingCancel in the TWS window (whoever cancelled it), do not sell by hand and do nothing more;
> wait until it shows Cancelled or Filled. (3) Look at the TLT position in the TWS window. Only if it shows 1: sell
> 1 there with a limit at the bid (lower it a tick at a time until it fills) and wait until it
> shows 0. If it shows 0: do NOT sell. (4) After a manual sale, run abort at once: the protective
> stop is still working until then and must not trigger on a share you no longer hold. Abort
> cancels the stop only when this script itself reads the account flat; if it reports the stop
> left working while TWS shows 0, cancel that TLT stop in the TWS window yourself at once. Never
> cancel the stop while TWS shows 1.

A manual sale is not an execution of the experiment, so after one the experiment's own fills
still say 1 while the position read says 0: abort then reads a disagreement and leaves the stop
working (`ABORT_STOP_LEFT_WORKING`), and the owner cancels that stop in TWS by hand, as step (4)
says. With no protective stop of this client working at all, the result is
`ABORT_NOT_FLAT_NO_STOP`. Abort reports the cancels it asked for apart from those a later read
confirms (gone from open orders and Cancelled in the completed orders): "asked TWS to cancel N
other order(s); M confirmed cancelled by a later read; NOT confirmed: order X (PendingCancel) -
treat it as still working". Its instruction is built from a read made after those requests.

When read and fills agree on 0, it instead says "run abort to cancel this client's N working
order(s), then confirm in TWS that the TLT position is 0 and no TLT order is working", or, with
nothing working, "nothing to do; confirm in TWS ...". No message contains an unconditional sell
(test: every ending x every state).

| Result | Cause printed | The owner does |
|---|---|---|
| `STAGE2_UNEXPECTED_FILL` | the entry filled; its stop is working (status, in open orders) or NOT working (status, in or not in open orders); stage 3 blocked | the TWS procedure |
| `STAGE2_PARENT_NOT_CONFIRMED_CANCELLED` | the parent was not confirmed cancelled; its child was left alone | the TWS procedure, or abort if the reads agree on flat |
| `STAGE2_FAILED` | the read-back, cancels or completed orders did not show what stage 2 needs | abort if the reads agree on flat with orders working; otherwise the TWS procedure |
| `STAGE3_ENTRY_NOT_FILLED` | the entry did not fill in time | normally flat with the bracket working: abort (it re-reads first: if the entry filled meanwhile, it leaves the stop working); otherwise the TWS procedure |
| `STAGE3_PROTECTION_UNCONFIRMED` | the entry filled; the stop was not confirmed within 15 s | the TWS procedure |
| `STAGE3_PROTECTION_LOST` | POSITION_OPEN_PROTECTION_ABSENT when the close was refused after the stop was cancelled (nothing sent); then, as read: "the core placed the protective stop again; a protective stop is working (status)", or that none is working | the TWS procedure |
| `STAGE3_CLOSE_REFUSED` | the close was REFUSED (or REJECTED / HALTED), with the core's reasons, e.g. `EXIT_WITHOUT_QUOTE` (with `AFTER_NETTING` when the read after the netting had no usable quote); then the stop as read, as above | the TWS procedure (sell only if TWS shows 1, abort after) |
| `STAGE3_CLOSE_NOT_FILLED` | the closing limit did not fill in 2 attempts; each was cancelled (confirmed) and the protective stop placed again: "a protective stop is working (status) as read" | the TWS procedure (the share is held with its stop: sell only if TWS shows 1, abort right after) |
| `STAGE3_CLOSE_OUTCOME_UNKNOWN` | the closing limit (ref, limit) MAY STILL BE WORKING OR MAY HAVE FILLED: its cancel was not confirmed or its acknowledgement was lost; nothing more was sent and no stop was placed again, so a share still held may be UNPROTECTED | the TWS procedure (step 2 cancels the closing limit only if TWS shows it working) |
| `STAGE3_PROTECTION_NOT_RESTORED` | SHARE POSSIBLY UNPROTECTED: the closing limit was cancelled unfilled (confirmed) but the stop placed again was not confirmed working | the TWS procedure at once |
| `STAGE3_CLOSE_NO_QUOTE` | before a close attempt no LIVE quote with both sides at most 3 s old in 20 s of reads; no closing limit sent, the stop left as it was | the TWS procedure |
| `STAGE3_NO_USABLE_QUOTE` | before the entry no such quote; nothing was sent | nothing in TWS; stage 3 may run again (the count is still 2) |
| `STAGE3_ENTRY_REFUSED` | the core refused the entry (its reasons, e.g. `BROKER_QUOTE_STALE`); nothing was sent | nothing in TWS; stage 3 may run again |
| `STAGE3_NOT_CLEAN` | after the 15 s retry, reconciliation still not clean, or the count is not exactly 6 (first close filled) or 8 (second close filled) | the TWS procedure; with read and fills disagreeing, do not sell on the script's numbers; keep the evidence |
| `ABORT_NOT_FLAT_NO_STOP` | abort does not read the account flat and no protective stop of this client is working; it asked TWS to cancel the other orders and says how many a later read confirmed | the TWS procedure (no sale while any closing limit shows working or PendingCancel, whoever cancelled it) |
| `ABORT_STOP_LEFT_WORKING` | abort does not read the account flat; it left the protective stop(s) working and asked TWS to cancel the other orders (requested and confirmed counts apart) | the TWS procedure; if TWS shows TLT 0, cancel that stop in TWS yourself at once; if it shows 1, leave it |
| `STAGE1_QUOTE_NOT_USABLE` | no sample labelled LIVE or DELAYED with a bid and an ask (labels and last reason) | nothing to do in TWS (no order was sent); run stage 1 again |

## `paper-test-2` (YOUR CALL 17): defined in code, NOT authorized

**Nothing here may run.** `paper-test-2` is an experiment definition only: it needs the owner's
approval of the design (OWNER_DECISIONS YOUR CALL 17), an independent review of this code, the
owner's confirmations on the day and stage-by-stage authorization, as for `paper-test-1`.

**What is the same as `paper-test-1`** (`caps.py`: `PAPER_TEST_2` is `PAPER_TEST_1` with another
name and cap): the verified paper account only; TLT long, one share, $150 notional; LMT and STP,
DAY, regular hours only; the lifecycle stage's entry at the fresh ask (plus the optional
`stage3_entry_allowance_ticks`, which here applies to stage 4), the close at the fresh bid in two
attempts; the start cut-off (no stage 2, 3 or 4 starts at or after 15:00 New York) and the
liquid-hours rule; the halt file; `abort`. **What differs:** `max_submissions = 10`; five stages
(below); its own journal and evidence, both named after the experiment
(`<state_dir>/ibkr_paper_orders/paper-test-2.submissions` and `paper-test-2.evidence/`), so
`paper-test-1`'s journal is never touched. `paper-test-1` keeps its stages and behaviour.

**Config:** the same private file with `orders = "paper-test-2"`, then
`python scripts/ibkr_paper_init_journal.py` once (a new journal for this experiment). A stage name
of the other experiment is refused before connecting.

**After an acknowledgement timeout** (`ExperimentPlan.ack_timeout` in `experiment.py`): the session
always makes its bounded read-only reconciliation. For `paper-test-2` the value is `ACK_HALT` (the
owner's DECIDED 15 rule) in every stage: the reconciliation is written into the evidence, the stage
ends `STAGEn_ACK_UNKNOWN_HALTED` and raises; nothing is cancelled or re-sent; the printed
instruction is to reconcile by hand in TWS (`abort` only as a later step the owner may choose).
**The ONE exception to HALT:** a bracket accepted only in part in stage 3 (for example its stop
rejected at placement) keeps the session's parent cancel, because an entry without its stop must
not stay working; the stage ends `STAGE3_PARTIAL_BRACKET_PARENT_CANCEL_REQUESTED`, states each
order as read afterwards (reads only) and raises; nothing else is cancelled or sent. The alternative, `ACK_CANCEL_IF_WORKING` (one line of the definition; tested in
both settings), applies only to the unfillable stages 2 and 3: when the read shows every order
WORKING, the stage's confirmed cancels run and the stage ends `STAGEn_ACK_BY_RECONCILIATION`,
never a pass and never a resend. An acknowledgement found only by the reconciliation is never a
pass in either setting.

**"By callback"** (stages 2 and 3): for each order an `openOrder` AND an `orderStatus` carrying this
client's id must arrive within the acknowledgement wait (5 s) after that order's send, read from
the session's own event record. A message without a client id, a row of a later lookup and the
reconciliation do not count. The evidence (`callback_ack`, `working_order_messages`,
`session_diagnostics`) shows which fields TWS sent for the working order (client id, account and
perm id presence, status, whyHeld, the order's prices, OCA group, transmit).

| Stage | Command | Passes only if | Count |
|---|---|---|---|
| 0 | `python scripts/ibkr_paper_experiment.py stage0-refusal` | as `paper-test-1` stage 0 | 0 |
| 1 | `python scripts/ibkr_paper_experiment.py stage1-lookups` | as `paper-test-1` stage 1 (stage 4 needs a LIVE quote recorded here) | 0 |
| 2 | `python scripts/ibkr_paper_experiment.py stage2-single-unfillable` | ONE BUY 1 LMT at 90% of the bid, transmitted on its own, no child: acknowledged by callback (above); then its cancel; then a later read shows it gone from open orders and Cancelled in completed orders, no execution, position 0 | 1 |
| 3 | `python scripts/ibkr_paper_experiment.py stage3-unfillable-bracket` | `paper-test-1`'s unfillable bracket, both orders acknowledged by callback; parent cancelled first and confirmed; both confirmed by a later read; what TWS did to the child when the parent was cancelled is recorded (`child_on_parent_cancel`) | 2 |
| 4 | `python scripts/ibkr_paper_experiment.py stage4-lifecycle` | `paper-test-1`'s stage 3 (entry, stop 1.00 below, one raise of 0.10, the close in two attempts, reconciliation clean, exactly 7 or 9 used in total), plus, after the entry fills and before the raise (below) | at most 7 |
| any | `python scripts/ibkr_paper_experiment.py abort` | as `paper-test-1` | 0 |

**Residual risk of stage 2:** its single order has NO protective stop. It is priced at 90% of the
bid and should not fill; if it ever did, the result would be one unprotected TLT share
(`STAGE2_UNEXPECTED_FILL`), to be closed by hand in TWS following the printed procedure; stage 3
is then blocked.

**"Stop working" in paper-test-2's messages and `abort`'s report** is judged only from the
broker's own open-orders answer: a stop the session still tracks but the broker's answer does not
show is reported as not working ("check it in TWS"), never as working. This changes reporting and
the stage-4 restore wait only: what `abort` cancels is decided exactly as for `paper-test-1`.

**Stage 4, the protective stop after the entry fills** (the owner's requirement, DECIDED 16). Reads
only; nothing is sent. Within `PROTECTION_SETTLE_SECONDS` (15 s) of the entry's fill (its
`execDetails`, else its Filled status): (1) an `orderStatus` for the stop carrying this client's id,
received after the fill, PreSubmitted or Submitted (each message is recorded with its time after
the fill, whether it arrived while a lookup was open, and any whyHeld; TWS uses the same message
unprompted and in a lookup reply, so both count and are marked); (2) an open-orders read in which
the BROKER's answer (not the session's own state) shows the stop working at its stop price,
quantity 1, linked to the entry; (3) the position read 1 equal to the experiment's own fills 1. The
stop's fields as TWS reports them (`stop_fields_as_reported`: prices, including any limit the
broker added, OCA group and type, parent perm id) are recorded. Then `STOP_HOLD_SECONDS` (30 s),
and the read again: the stop still working, the position still 1. A failure of the first check ends
`STAGE4_PROTECTION_UNCONFIRMED`, of the second `STAGE4_PROTECTION_LOST`, with the TWS procedure;
nothing more is sent (the stop is left working). The stop is never deliberately triggered. Stage 4
also needs 61 minutes of liquid hours left (60 plus the 30 s hold, rounded up).

| Stage | Endings (`result`) |
|---|---|
| 2 | `STAGE2_PASSED`; `STAGE2_ACK_UNKNOWN_HALTED`; `STAGE2_ACK_BY_RECONCILIATION` (alternative policy only); `STAGE2_ACK_NOT_BY_CALLBACK`; `STAGE2_REJECTED`; `STAGE2_UNEXPECTED_FILL` (a share without a stop: the TWS procedure); `STAGE2_CANCEL_NOT_CONFIRMED_BY_READ`; `STAGE2_FAILED` |
| 3 | `STAGE3_PASSED`; `STAGE3_ACK_UNKNOWN_HALTED`; `STAGE3_PARTIAL_BRACKET_PARENT_CANCEL_REQUESTED` (the one exception to HALT; under the alternative policy: a `PartialBracket` error as for `paper-test-1`); `STAGE3_ACK_BY_RECONCILIATION` (alternative only); `STAGE3_ACK_NOT_BY_CALLBACK`; `STAGE3_UNEXPECTED_FILL`; `STAGE3_PARENT_NOT_CONFIRMED_CANCELLED`; `STAGE3_CHILD_NOT_CONFIRMED_CANCELLED`; `STAGE3_CANCEL_NOT_CONFIRMED_BY_READ`; `STAGE3_FAILED` |
| 4 | `STAGE4_PASSED`; `STAGE4_NO_USABLE_QUOTE`; `STAGE4_ENTRY_REFUSED`; `STAGE4_ENTRY_NOT_FILLED`; `STAGE4_PROTECTION_UNCONFIRMED`; `STAGE4_PROTECTION_LOST`; `STAGE4_CLOSE_NO_QUOTE`; `STAGE4_CLOSE_REFUSED`; `STAGE4_CLOSE_OUTCOME_UNKNOWN`; `STAGE4_PROTECTION_NOT_RESTORED`; `STAGE4_CLOSE_NOT_FILLED`; `STAGE4_NOT_CLEAN` |

Before stage 2 and again before stages 3 and 4: the full suite with the SDK at the exact commit, as
for `paper-test-1`, recorded beside `paper-test-2.evidence/`; the TWS API message log on at Detail
level and the state of "Bypass Order Precautions for API orders" recorded.

## `paper-test-3` (DECIDED 71 and 72): one SPY share with index-fired protection, defined in code, NOT authorized

**Nothing here may run.** `paper-test-3` is an experiment definition only. Running any stage needs
the owner's merge of this code after an independent review, then the owner's ONE approval of the
named session (below). The owner's decision 72 is read as the go-ahead to BUILD it; he has not
ruled in words on the four points below, which are his merge decision.

**The four points for the owner's merge decision**

1. **New cap: order value 1,000 USD per order** (was 150 USD). A limit order: quantity x limit.
   The conditional market SELL has no price: it is judged at the live SPY bid read for that very
   submission (`PaperOrderSession.market_quote`: market-data type 1, labelled LIVE, both sides
   present, bid not above ask, each side at most 3 s old by the read-only adapter's own per-side
   times). **Changed after the independent review (the lead's decision; the owner accepts or
   reverses it at merge):** such a SELL protects a bracketed BUY or reduces a held long, so it can
   only reduce exposure, and it is never refused solely because no usable quote exists. Without
   one, a bracket child (placed with its entry, or amended later) is valued at its BUY parent's
   limit, and an exit of a held share placed again without a parent at the price this
   experiment's own entry filled at (`guard.market_sell_value`). Every other refusal stays: no
   held share and no parent, more than the share, the condition and group rules, and the cap
   itself against that value. A market SELL with no value at all is refused
   (`MARKET_PRICE_UNKNOWN`). As first built, a protective exit could be refused for want of a
   quote, in the very moment the fallback had to put protection back.
2. **New cap: order types LMT, and MKT ONLY as a SELL that carries the one allowed condition and
   either is a protective child no larger than its BUY parent or reduces a held long.** A BUY is a
   limit, always (`BUY_NOT_LIMIT`). No stop order in this experiment.
3. **New cap: 13 submissions** (1 + 3 + 9). Every PLACE_ORDER counts, amendments included.
4. **Stage 4's exit is the trigger:** the stop exit's level is moved above the live index on
   purpose so that the broker releases the market sale. If no release is seen in 20 s, the
   fallback (a usable quote read first, while the exits still work; then both exits cancelled and
   confirmed and a limit close at that bid, two attempts) normally ends the account flat, and the
   stage is NOT passed.

### The caps (`caps.PAPER_TEST_3`)

| Cap | Value |
|---|---|
| Instrument | SPY, STK, USD, SMART with primary exchange ARCA; the conId the session itself resolves |
| Size | 1 share per order; 1 share net, counting working buys; long only |
| Order value | 1,000 USD per order (point 1 above: a conditional market SELL at the live bid, else its parent's limit or the entry's fill price) |
| Order types | LMT; MKT only as the conditional protective SELL (point 2 above) |
| Conditions | at most ONE per order and only this one: a price condition on the S&P 500 index (SPX, IND, CBOE, USD; the conId the session resolves with its own lookup, exactly one match or the stage refuses), fired by its LAST price (trigger method 2, "Last", from `ibapi/order_condition.py`); `conditionsCancelOrder` false and `conditionsIgnoreRth` false, both sent with explicit presence; `conditionsIncludeOvernight` left absent (the SDK refuses to send it below server version 226); no other condition type, no conjunction |
| One-cancels-all | only the two exits of one entry, one group named `paper-test-3:<entry ref>.OCA`, type 1 (`ocaType` "1 = CANCEL_WITH_BLOCK" in `ibapi/order.py`, the only place the SDK names it) |
| Submissions | 13 (point 3 above) |
| Time | DAY; regular hours only (`outsideRth` false, the broker-reported liquid hours); no stage 2, 3 or 4 starts at or after 15:00 New York; stages 2 and 3 need 60 minutes of liquid hours left, stage 4 61 |

The three caps fields added for this experiment (`index_condition`, `oca_type`,
`market_quote_max_age_seconds`) are left out of the caps digest while at their defaults, so the
digests and journal headers of `paper-test-1` and `paper-test-2` are byte for byte what they were
(test `test_the_earlier_experiments_caps_and_digests_are_unchanged`). The journal format is
unchanged: a conditional order's line records its side, quantity, type and parent, not its
condition; the stage evidence records the condition as sent and as echoed.

### The guard and the wire

Every order still passes `order_guard` immediately before its PLACE_ORDER and the wire re-check.
New refusals, each refused for `paper-test-1` and `paper-test-2` exactly as before (a market order
there is still `MARKET_ORDER`; any condition is `CONDITION_NOT_ALLOWED`, and the wire refuses the
condition field):

| Code | Refused when |
|---|---|
| `CONDITION_NOT_ALLOWED` | the experiment's caps allow no condition |
| `CONDITION_COUNT` | more than one condition |
| `CONDITION_KIND` | not a price condition fired by the last price, or the cancel-order or outside-hours flag set |
| `CONDITION_CONTRACT` | not on the index this session resolved, or no index resolved |
| `CONDITION_LEVEL_INVALID` | the level is not positive or not on the index's tick (never rounded) |
| `MARKET_WITHOUT_CONDITION` | a market SELL without the condition |
| `MARKET_NOT_PROTECTIVE` | a conditional market SELL with no BUY parent and nothing held (it would open a short) |
| `MARKET_PRICE_UNKNOWN` | a conditional market SELL with no value: no live two-sided SPY quote at most 3 s old for this submission, and neither a bracket child with a known BUY parent limit nor an exit of a held share with a known entry fill price |
| `OCA_INVALID` | a group that is not exactly the two SELL exits of one entry, of the same quantity, children of the same parent, named and typed as above; or a bracket of two exits without the group |
| `CONDITIONAL_MODIFICATION_INVALID` | an amendment of a conditional order that changes anything but its condition's level (side, quantity, type, group, parent, direction, trigger); and (the session's own check, made again immediately before the frame) an amendment of an exit whose sibling, another order of this client with the same parent, has reported a fill |

The wire check (`session._wire_check`) re-checks the decoded PLACE_ORDER for this experiment:
at most one condition, of type price, on the resolved index's conId and CBOE, with a direction,
a positive level and trigger method 2; both condition flags present and false; a market order only
as a SELL with exactly one condition and no price; a group only on a SELL child, named from the
experiment's prefix, of type 1. When a SELL is judged against the other working SELLs (no more
than the position less those), a working SELL is netted as its one-cancels-all sibling, and two
such siblings count once, only when they are children of the same parent AND in the same
non-empty group (the earlier experiments, whose caps define no group type, keep "the same
parent"). `IbkrPaperBroker` is unchanged: `supports_price_conditions()` is False and `submit`
refuses a condition. The interface for the runtime connection is described in `conditions.py`
and `index_orders.py` (and outside the repository in `orchestration/paper3/INTERFACE.md`).

### What is echoed, and how it is compared

From the SDK source (`decoder.py` `processOpenOrderMsgProtoBuf`): TWS's OPEN_ORDER protobuf
message reaches `EWrapper.openOrderProtoBuf` first (the raw message, field presence intact), then
`decoder_utils.decodeOrder` builds the SDK order: one `PriceCondition` per condition of type 1,
each field set only when present (else the constructor's `None`); the order's condition flags and
`ocaType` only when present (else False and 0). After every submission and amendment, the stage
takes the FIRST such message for the order that arrives by callback (not in a lookup's reply)
within the acknowledgement wait and compares it with what was sent: the order's side, type,
quantity and parent; the number of conditions, each condition's type, index conId, exchange,
level, direction and trigger method; the cancel-order, outside-hours and overnight flags (the
overnight flag is never sent, so the SDK's False is expected); the group's name and type. An
absent direction is a difference (the SDK reads `None`). A missing or different echo fails the
stage, with both sides in the evidence (`echo` / `echoes` / `amendments`), and the raw message's
field presence beside it (`session_diagnostics.condition_echoes`, `wire`). An absent cancel-order
or outside-hours flag reads as the SDK's False, the same as sent, so the comparison cannot see
it: a flag sent explicitly that the broker's message does not carry is reported on its own line
of the capability table (`FLAGS`: `SHOWN`, `ABSENT IN THE ECHO` or `NOT SHOWN`), never as a
failure; it is a question the session answers.

### The stages (`experiment.PAPER_TEST_3_PLAN`, `paper_test_3.py`)

Each stage is one command, runs once, writes one evidence file and stops, as for `paper-test-2`
(the previous stage must have passed; a passed stage never repeats; a stage that submitted never
repeats). The acknowledgement rule is `paper-test-2`'s HALT.

| Stage | Command | Passes only if | Count |
|---|---|---|---|
| 0 | `stage0-refusal` | as `paper-test-1` stage 0 (Read-Only API ON: order mode refuses) | 0 |
| 1 | `stage1-lookups` | reads only: the four lookups complete; SPY 0 and no working order of any client; SPX resolved, exactly one match; a LIVE SPY quote (type 1, both sides at most 3 s old) and a LIVE SPX last (type 1) whose own timestamp is at most 5 s old. Repeatable until it passes. It also records, without judging them, the index's conId and minimum tick (`index_contract`) and its prints over 10 s, each with its own time (`index_cadence`): **the owner compares that conId with the one the read-only quote check showed** (no expected conId is written in the code) and looks at the cadence the trigger of stage 4 will rely on | 0 |
| 2 | `stage2-conditional-single` | ONE unfillable BUY of one share, a limit at 80% of the bid (a fifth under it, rounded down to the tick; changed after the review, below), carrying the condition "the index at or BELOW its live last less a tenth" (false and far away, the same distance as the specification's "above"; changed after the review, below): acknowledged by callback (openOrder and orderStatus naming this client) within 5 s; the echo shows the condition exactly as sent, its direction included; its cancel confirmed by a later read; no execution; no share held | 1 |
| 3 | `stage3-conditional-bracket` | an unfillable BUY of one share, a limit at 90% of the bid (a tenth under it; it carries no condition), as a parent (not transmitted until the last child), with two children in one group: SELL 1 SPY at market when SPX is at or below its live last - 3%, and at or above + 3%. All three acknowledged by callback; both children echo their condition and their group; the parent cancelled and confirmed; THEN 5 s of waiting, sending and reading nothing, before any child is touched, and what TWS itself did to the children is recorded (`children_on_parent_cancel`: every callback within the 5 s, the read after it, who cancelled each); a child still working is then cancelled; all three confirmed cancelled by a later read; no execution; SPY 0 | 3 |
| 4 | `stage4-index-lifecycle` | step by step below | 5 on a pass, at most 9 |
| any | `abort` | below | 0 |

**Stage 2's direction (changed after the independent review, the lead's decision; the owner
accepts or reverses it at merge).** The specification's stage 2 condition was "at or ABOVE its
live last plus a tenth". A false direction (`isMore` false) is the field TWS might leave out of
its echo, and it was first sent in stage 3, which can never be repeated; stage 2 now probes it,
equally false and equally far, while nothing is held. One thing differs: the only way the BELOW
condition could become true (the index falling a tenth within the seconds the order works) is
also a way a limit a tenth under the bid could fill, whereas under ABOVE the limit could not.
**So stage 2's limit is a fifth under the bid** (80% of it, rounded down to the tick; the
review's recommendation, the lead's decision; the owner accepts or reverses it at merge): a fill
would then need a fall beyond the level at which the market-wide halts close trading for the
day, which makes that path practically impossible. It is a constant of this experiment only
(`paper_test_3.STAGE2_LIMIT_FRACTION`); the shared fraction of `paper-test-2` is unchanged, and
stage 3's parent, which carries no condition, stays a tenth under. If such a fill happened anyway
the stage would end `STAGE2_UNEXPECTED_FILL` with one share held and no exit (the TWS procedure).

**Stage 4, step by step** (the levels are computed from the live SPX last read in the stage; the
fractions and points are code constants in `paper_test_3.py`):

1. **Reads.** SPX resolved and held as a type-1 stream; a LIVE SPY quote and a LIVE SPX last
   (each as in stage 1). None: nothing sent, `STAGE4_NO_USABLE_QUOTE`, the stage may run again.
2. **Entry.** BUY 1 SPY LMT at the ask (plus the owner's optional
   `stage3_entry_allowance_ticks`, 0 when absent, as for `paper-test-2`'s lifecycle), with the stop
   exit (SELL 1 at market when SPX is at or below the live last - 1.5%, rounded down to the
   index's tick) and the target exit (at or above + 1.5%, rounded up), in one group. All three
   acknowledged by callback and echoed as sent, else the entry and its exits are cancelled
   (confirmed) and the stage ends. The entry must fill within 120 s, else the same cancels and
   `STAGE4_ENTRY_NOT_FILLED`.
3. **Protection confirmed.** Within 15 s of the entry's fill, and again after a 30 s hold: each
   exit reported working (PreSubmitted or Submitted) by an orderStatus naming this client after the
   fill (or after the hold; a lookup's reply counts and is marked), each in the BROKER's open-orders
   answer working, quantity 1, linked to the entry, its condition and group echoed there exactly as
   sent; the position read 1 equal to the experiment's own fills 1. A position disagreement halts.
   Otherwise a failure ends in the fallback close.
4. **Stop raised.** One amendment: the stop exit's level up 10 index points; it passes only when
   the broker's echo shows the new level and is otherwise as sent. Rejected or refused (the
   original stands), or echoed with the new level but another field different: the fallback
   close (`STAGE4_RAISE_NOT_ECHOED`). No echo showing the new level within the acknowledgement
   wait (no echo at all, or one with another level): `STAGE4_RAISE_OUTCOME_UNKNOWN`, a halt;
   nothing is re-sent.
5. **The trigger.** A fresh SPX last (LIVE, timestamp at most 5 s old); one amendment moves the
   stop exit's level to 5 index points ABOVE it (rounded up), so that "at or below the level" is
   true at the index's next print. Within 20 s of the amendment's send: the broker releases the
   market sale and reports its fill, and cancels the target exit itself (one-cancels-all), by
   callback. The release's own Submitted status is recorded when it arrives (`trigger`,
   `release_seen`), not required: a release may be reported only by its fill. Then, reads only
   (retried up to 15 s): position read 0 equal to own fills 0, no working order of this client in
   the broker's answer, the executions with their prices, the completed orders (entry Filled,
   stop exit Filled, target exit Cancelled), and the count exactly 9 (`STAGE4_PASSED`).
6. **No release in 20 s (the fallback, never a pass).** At most 2 close attempts. Each reads a
   usable quote of the share FIRST, while the protection still works (the first attempt: the
   two exits; the second: the protection placed again); none: nothing is cancelled and the
   stage ends `STAGE4_CLOSE_NO_QUOTE` with that protection still working, and the message says
   which. Only then is the protection cancelled (the stop exit first, then the target exit) and
   confirmed by a read, and the closing limit (a SELL of the one share) sent at that quote's
   bid; it works for 10 s. The bid is then a few seconds old (the confirming reads come
   between); if the price fell meanwhile the limit rests and is cancelled. An unfilled close is
   cancelled (confirmed) and the protection placed again before the next attempt: one index
   exit at the last confirmed stop level, without a parent (without a usable quote it is valued
   at the entry's fill price, point 1), confirmed working by the broker's answer within 15 s.
   After the last unfilled attempt the share is held with that exit
   (`STAGE4_CLOSE_NOT_FILLED`). Worst case: 3 + 1 + 1 + (1 + 1) x 2 = 9.

The evidence records, for every stage: each frame sent and each acknowledgement with its delay and
whether by callback (`callback_ack`, `session_diagnostics.order_events`); the conditions and
groups as sent and as echoed; every quote read; for stage 3 what the broker did to the children;
for stage 4 a `timeline` (the bracket, the fill, each amendment sent and acknowledged by its echo,
the first index print at or beyond the trigger level seen by the session, the exit's release, its
fill, the sibling's cancel and who cancelled it), the fill prices of every execution
(`executions`, `lookups_after`), the final position, open orders, executions and completed orders
by lookup; for stage 1 the index's conId, minimum tick and print cadence; for stage 2 its limit
with the bid and the fraction of it (`order`, repeated in the proof of C2); and at the end a
capability table C1 to C8 (`capabilities`: SHOWN, NOT SHOWN or FAILED, each with the fields that
prove it; a capability a stage does not address is NOT SHOWN there), with the `FLAGS` line
(above) beside it.

### The main hazard: a second exit after the share is sold

After one exit has sold the share, the other exit is a market SELL that would open a short if it
ever fired. The handling:

- the two exits are one one-cancels-all group of type 1, held at the broker;
- the moment either exit reports any fill (its status or an execution of this client), as stage 4
  sees it: the waits for the entry's fill, the hold and the trigger's 20 s look at both exits
  every 0.05 s, the protection checks between their reads, the trigger's index read before every
  poll (every 0.1 s) and the fallback's quote reads before every read; the waits that do not
  look are bounded: the acknowledgement and echo waits of the bracket and of each amendment (at
  most the 5 s acknowledgement wait each), the confirming reads (at most 3 reads 2 s apart) and
  the close's own 10 s (the exits are cancelled then); a look follows each of them, comes before
  every amendment, and comes on any exception (below). Then `_secure_sibling` runs: it waits up
  to 2 s (`SIBLING_WAIT_SECONDS`) for the broker's own cancel of the sibling; if none, this
  runner sends the cancel itself and waits as long again; then a read must show the sibling gone
  from the open orders and Cancelled in the completed orders;
- a sibling whose cancel cannot be confirmed HALTS the stage (`STAGE4_SIBLING_NOT_CONFIRMED_CANCELLED`)
  with the instruction "CANCEL ORDER <id> IN THE TWS WINDOW AT ONCE", naming the order (its id,
  reference, direction and level); a sibling that also filled is `STAGE4_BOTH_EXITS_FILLED` (the
  account may be short one share);
- no stage ends passed with a working SPY order of this client (stage 4 needs none in the broker's
  answer; stages 2 and 3 need every order confirmed cancelled); the same holds after the fallback
  close, which cancels both exits (each confirmed) before any closing limit, and the guard refuses
  a closing limit beside a working exit (`SELL_EXCEEDS_POSITION`);
- no amendment is sent once an exit has reported a fill (stage 4 looks before every amendment and
  after the trigger's index read, which itself stops at an exit's fill; and the session's own
  re-check immediately before an amendment's frame, under the lock the fill reports need,
  refuses it once a sibling exit has reported a fill, which closes the window of the amendment's
  own reads);
- every way out of stage 4 by an exception, once the bracket may have left (an amendment, a
  placement, a read or a wait that raises, or an interruption), goes through the same handling:
  if an exit has reported a fill, `_secure_sibling` runs first (the halt naming the sibling when
  its cancel cannot be confirmed); otherwise, and after a secured sibling, the stage HALTS with
  `STAGE4_INTERRUPTED`, its message built from fresh reads of the position and the working orders
  (a read that fails is said to have failed). Nothing is re-sent. An interruption (Ctrl-C, or a
  `SystemExit`) passes the script's own error handling, so the stage itself prints that message
  at once and writes the evidence before the interruption ends the script.

Why an unintended fire within those seconds is implausible: from the first fill report to the
sibling's confirmed cancel takes about 2 s when the broker cancels it and at most about 15 s when
every wait and read is needed. In stage 4 the target exit sits one and a half percent above the
index level at the entry, so it would fire in that window only if the index rose by that much
within those seconds; the stop exit, if it were the sibling, sits about as far below. The index
rarely moves that much in a whole day. **Implausible is not impossible** (a market-wide shock): the
halt and its printed instruction are the protection, not the distance.

### Halts, endings and what the owner does

Halts as in `paper-test-2`: the first unknown outcome, missing acknowledgement, unconfirmed cancel,
unexpected fill or position disagreement ends the stage; nothing is re-sent; the message is
`<RESULT>: <cause>. Now: <state as read>. <what to do>`, built from reads only. After a halt the
instruction is to reconcile by hand in TWS (abort only as a later step the owner may choose).

No instruction leaves a market SELL working on a share that is gone, or puts anything before its
cancel. A sale by hand while an index exit works (the TWS procedure, and the halt's
reconciliation): the moment the sale shows Filled, the owner cancels every index exit of the
experiment in the TWS window at once, and only then runs abort, to check (after a sale by hand
the script's own fills still count the share while the position read does not, so abort never
cancels those exits itself); if an index exit shows Filled while the owner's sale still rests,
the owner cancels the sale at once. When the script reads the account flat while an index exit
still works, its message says so first: cancel every index exit of the experiment in the TWS
window at once, then abort.

Every other ending prints the SPY TWS procedure:

> Never sell, buy or cancel by hand in TWS while this script is still running. In the TWS window:
> (1) if an index exit of this experiment (a SELL of the share at market that the index releases)
> shows Filled while its sibling exit still shows working, cancel that sibling at once; if an
> index exit shows Filled while a closing limit of this experiment (this script's or yours) still
> rests, cancel that closing limit at once. (2) Open the Trades panel: if it already shows a sale
> of this experiment today, do not sell in step (4). (3) Cancel a resting closing limit of this
> experiment only if you can see it working there, never an index exit while TWS shows the share
> held. While any closing limit of this experiment shows working or PendingCancel in the TWS
> window (whoever cancelled it), do not sell by hand and do nothing more than step (1) says; wait
> until it shows Cancelled or Filled. (4) Look at the SPY position in the TWS window. If it shows
> 0: do NOT sell, and cancel at once every SPY index exit of this experiment still working there.
> Only if it shows 1 (and step (2) found no sale): sell 1 there with a limit at the bid (lower it
> a tick at a time until it fills). The moment your sale shows Filled, cancel every SPY index exit
> of this experiment in the TWS window at once (it would sell a share you no longer hold); if an
> index exit shows Filled while your sale still rests, cancel your sale at once. If it shows -1
> (for any reason): cancel every working order of this experiment there, then buy 1 with a limit
> at the ask (raise it a tick at a time until it fills) and wait until it shows 0. (5) Only then
> run abort, to check: it re-reads and cancels this client's orders only when it reads the account
> flat; if it reports an exit left working while TWS shows 0, cancel that index exit in the TWS
> window yourself at once.

| Result | Kind | The owner does |
|---|---|---|
| `STAGE1_QUOTE_NOT_USABLE`, `STAGE1_INDEX_NOT_RESOLVED`, `STAGE1_NOT_FLAT` | nothing sent | stage 1 may run again (for NOT_FLAT, settle the account in TWS first) |
| `STAGE2_NO_USABLE_QUOTE`, `STAGE2_REFUSED`, `STAGE3_NO_USABLE_QUOTE`, `STAGE3_REFUSED`, `STAGE4_NO_USABLE_QUOTE`, `STAGE4_ENTRY_REFUSED` | nothing sent | the stage may run again |
| `STAGE2_ACK_UNKNOWN_HALTED`, `STAGE3_ACK_UNKNOWN_HALTED`, `STAGE4_ACK_UNKNOWN_HALTED` | halt | reconcile by hand in TWS |
| `STAGE2_WIRE_REFUSED` | halt: the wire check refused the order after the guard allowed it (a defect of this code, named in the message and in the evidence's `error`); its frame never left, but the submission is counted, so stage 2 cannot run again | reconcile by hand in TWS (nothing should be there); the build is not fit for a session |
| `STAGE3_PARTIAL_BRACKET_PARENT_CANCEL_REQUESTED`, `STAGE4_PARTIAL_BRACKET_PARENT_CANCEL_REQUESTED` | halt (the session asked the entry's cancel: the one exception) | reconcile by hand in TWS |
| `STAGE2_REJECTED`, `STAGE2_ECHO_MISMATCH`, `STAGE2_ACK_NOT_BY_CALLBACK`, `STAGE2_CANCEL_NOT_CONFIRMED_BY_READ`, `STAGE2_FAILED`, and the same for stage 3 | ending: the orders cancelled (each stated as read) | the TWS procedure; when the reads agree on flat, abort (an index exit the message names as still working is cancelled in TWS at once first) |
| `STAGE2_UNEXPECTED_FILL` | ending: a share without protection | the TWS procedure; stage 3 is blocked |
| `STAGE3_UNEXPECTED_FILL`, `STAGE3_PARENT_NOT_CONFIRMED_CANCELLED` | halt: the exits are left (they protect a share possibly held) | reconcile by hand in TWS |
| `STAGE3_SIBLING_NOT_CONFIRMED_CANCELLED`, `STAGE4_SIBLING_NOT_CONFIRMED_CANCELLED` | halt | cancel the named order in TWS at once, then reconcile |
| `STAGE3_BOTH_EXITS_FILLED`, `STAGE4_BOTH_EXITS_FILLED` | halt: the account may be short one share | reconcile by hand: only if TWS shows -1, buy 1 there (limit at the ask) |
| `STAGE4_ACK_NOT_BY_CALLBACK`, `STAGE4_ECHO_MISMATCH` (before the fill), `STAGE4_ENTRY_NOT_FILLED` | ending: the entry and its exits cancelled and confirmed | confirm in TWS |
| `STAGE4_ENTRY_NOT_CONFIRMED_CANCELLED`, `STAGE4_CANCEL_NOT_CONFIRMED_BY_READ` | halt | reconcile by hand in TWS |
| `STAGE4_PROTECTION_UNCONFIRMED`, `STAGE4_PROTECTION_LOST`, `STAGE4_RAISE_NOT_ECHOED`, `STAGE4_TRIGGER_NO_INDEX`, `STAGE4_TRIGGER_NOT_SENT`, `STAGE4_TRIGGER_REJECTED`, `STAGE4_TRIGGER_NOT_RELEASED` | the fallback close (never a pass); the result names why | normally flat: confirm in TWS; otherwise as the message says |
| `STAGE4_POSITION_DISAGREEMENT`, `STAGE4_RAISE_OUTCOME_UNKNOWN`, `STAGE4_TRIGGER_OUTCOME_UNKNOWN` | halt | reconcile by hand in TWS |
| `STAGE4_EXIT_FILLED_UNEXPECTEDLY`, `STAGE4_TARGET_EXIT_FILLED`, `STAGE4_TRIGGER_LATE`, `STAGE4_SIBLING_CANCELLED_BY_RUNNER`, `STAGE4_ECHO_MISMATCH` (after the trigger), `STAGE4_NOT_CLEAN` | ending after a sale, sibling confirmed cancelled; not a pass | confirm flat in TWS |
| `STAGE4_EXIT_CANCEL_NOT_CONFIRMED`, `STAGE4_PROTECTION_CANCEL_NOT_CONFIRMED`, `STAGE4_CLOSE_OUTCOME_UNKNOWN`, `STAGE4_PROTECTION_NOT_RESTORED` | halt | reconcile by hand in TWS at once (a share may be unprotected) |
| `STAGE4_CLOSE_NO_QUOTE` at the first close attempt | halt: no usable quote, so nothing was cancelled; both index exits still working | reconcile by hand in TWS |
| `STAGE4_INTERRUPTED` | halt: an unexpected error or an interruption (Ctrl-C; named in the message and in the evidence's `error`) ended stage 4; an exit's fill was handled first; after an interruption the message is printed and the evidence written before the script stops | reconcile by hand in TWS at once, as the message's reads say (a share may be unprotected) |
| `STAGE4_CLOSE_REFUSED`, `STAGE4_CLOSE_NO_QUOTE` at the second close attempt (its quote read before the protection placed again was cancelled: that exit is left working), `STAGE4_CLOSE_NOT_FILLED` | ending: the share held with the protection placed again | the TWS procedure (sell only if TWS shows 1; the moment the sale shows Filled, cancel the index exit in TWS at once; then abort, to check) |
| `ABORT_EXIT_LEFT_WORKING`, `ABORT_NOT_FLAT_NO_EXIT`, `ABORT_SHORT_POSITION` | abort | as printed |
| `ABORT_ORDERS_NOT_READ` | halt: abort could not read this client's working orders, so it cancelled nothing | reconcile by hand in TWS |

**`abort`** re-reads the position and the experiment's own fills first. When they agree on flat (or
on a short, which an exit could only deepen) it cancels every working order of this client by its
own id; otherwise it never cancels an index exit (a SELL at market of this client) nor the entry of
one, only the other orders, and reports `ABORT_EXIT_LEFT_WORKING`. If it cannot read this
client's working orders it cancels nothing and halts (`ABORT_ORDERS_NOT_READ`), with the same
reconciliation by hand as every halt.

### What each capability means if it fails

| # | Capability | Shown in | If it fails |
|---|---|---|---|
| C1 | live SPX last with its own timestamp and a live SPY bid and ask through the API | stage 1 | no session; a market-data question for the owner |
| C2 | a price condition on the INDEX accepted for a stock order, and echoed | stage 2 | the design is not available at IBKR as specified: stop |
| C3 | an index-conditioned MARKET order as a bracket child, two of them in one group | stage 3 | protection placed after the fill instead: a different design, back to the owner |
| C4 | what TWS does to conditional children when their parent is cancelled | stage 3 | recorded either way; decides who cancels them |
| C5 | the conditions listed with the working orders after the fill; a level amended | stage 4 | no broker-confirmed protection: not passed, flat by the limit close |
| C6 | the condition FIRES on the index's last price, and how long it takes | stage 4, the trigger | the fallback close; the capability stays unproven |
| C7 | the broker cancels the sibling exit when one fills, and how it reports it | stage 4 | the runner cancels it (confirmed); recorded; not passed |
| C8 | a one-share market sale fills and is reported like a real fill (no precaution dialog blocks it) | stage 4 | manual close; recorded |

### What `paper-test-3` does NOT show

Conditional orders kept overnight or outside regular hours (they are never sent then); a feed gap
while a condition waits; the trigger's latency in a fast market (one session, one print); the
product's own path (the runtime, the mapping and the gateway are not used: the stages are scripted
at the order adapter, and `IbkrPaperBroker` still refuses conditions); and whether TWS honours the
explicit `transmit=false` and condition-flag presence (shown only indirectly, by what is echoed).

### Running `paper-test-3`: one recorded suite per build, checks per stage, one approval

Config: the same private file with `orders = "paper-test-3"`, then
`python scripts/ibkr_paper_init_journal.py` once (a new journal for this experiment; with
`PYTHONDONTWRITEBYTECODE=1`, as every command in the pinned checkout, below).

**The suite rule (the owner, 1 December 2026; it replaces the suite before each order-capable
stage for this experiment only):** ONE full suite with the broker SDK importable, on the
session's pinned commit in a clean checkout, COMPLETED BEFORE the US market opens on the session
day, recorded in the session's evidence; valid only while the build is unchanged (same commit,
same tree, same checkout, clean). `scripts/ibkr_paper_build_record.py` records it and checks it,
and the experiment script enforces it:

- **The checkout.** One used for nothing else (for example a new `git worktree` of the pinned
  commit). Clean means: no tracked change, no untracked file, no ignored file under `src` or
  `scripts` (a bytecode cache, an extension module or a stray `.pyc` there could be imported
  instead of the reviewed source), and no ignored `*.py` file at the checkout's root (a
  `conftest.py` there would change the suite's own result); git's porcelain listing with ignored
  files is read NUL-separated, so an unusual file name cannot hide from it. Export
  `PYTHONDONTWRITEBYTECODE=1` in the shell before any command in it (the experiment script
  itself never writes bytecode); `git clean -ndX -- src scripts` lists the ignored files there,
  and `record` and `check` name the first five paths that are not clean.
- **Record, the evening before the session or its morning, before the open:**

      python scripts/ibkr_paper_build_record.py record --log <state_dir>/ibkr_paper_orders/paper-test-3.evidence/suite-<commit>.log --out <state_dir>/ibkr_paper_orders/paper-test-3.evidence/build-<commit>.json

  It refuses a checkout that is not clean and an SDK that does not import; then it RUNS the full
  suite itself (`tests` and `docs/research/g0_x_probe`) with the interpreter it runs under, in
  the checkout, with `TRADINGBOT_BLOCK_IBAPI`, `PYTEST_ADDOPTS` and `PYTEST_PLUGINS` removed from
  the environment (an exported `-k` or `--deselect` would otherwise shorten the run), `PYTHONPATH`
  the checkout's `src` and no bytecode written, its output into the log (a new file outside the
  checkout); then it checks the checkout again. A run that does not exit 0, whose last line
  reports a failure, an error, a deselected test or no passed test, or after which the checkout is
  not clean, is not recorded (and `check` refuses such a record). The record (a new file) holds the commit, the tree, the checkout's path, the Python
  and `ibapi` versions, where `tradingbot` was imported from, the command, the exact last line,
  the counts, the log's SHA-256 and when the suite started and completed. Its name must be
  exactly `build-<commit>.json` in that folder: the experiment script looks for it there.
- **The date rule (one rule, the same in the code and here):** the suite must have completed
  after the previous regular session's close (16:00 New York on the previous weekday: Monday's is
  Friday's) and before the session day's open (09:30 New York). The evening before counts; a
  record from any earlier day does not. Without a network the code cannot know market holidays:
  on the day after one it still takes the weekday before as the previous session, which only
  makes the rule stricter; **the owner checks that the session day itself is a trading day**.
- **Before EVERY stage:** `python scripts/ibkr_paper_build_record.py check --record <the record>`:
  exit 0 and `BUILD OK` only when this checkout is the recorded one, clean, at the recorded
  commit and tree; the log is still there with its hash; this Python and this `ibapi` are the
  recorded ones; `tradingbot` is imported from the recorded checkout's `src`; and the date rule
  holds. Stages 2, 3 and 4 do not rely on the owner running it: `scripts/ibkr_paper_experiment.py`
  refuses them before connecting (`refused (nothing was sent): BUILD REFUSED: ...`, exit 2)
  unless the same check passes for the checkout it runs from, against that checkout's
  `build-<commit>.json`, with its own Python, the SDK and the `tradingbot` it actually imported;
  it prints `build: OK ...` before the stage starts. Then the broker-state checks the stage itself
  makes (position, open orders, executions, completed orders).

**ONE owner approval for the named session:** it names the date, the pinned commit and the stages
in order, and covers those stages only. The lead reports after every stage; the owner can stop the
session at any stage boundary. TWS: the API message log at Detail, "Bypass Order Precautions for
API orders" recorded; Read-Only API ON for stage 0, OFF for stages 1 to 4, back ON at the end;
the owner at the paper TWS until the account is confirmed flat.

**Emergency stop for `paper-test-3`.** The TWS window is the source of truth. In the paper TWS:
cancel every working SPY order of the experiment you can see there (the two index exits are SELL
orders at market with a condition on the S&P 500 index; a resting closing limit is a SELL LMT);
while any SPY closing limit shows working or PendingCancel, do not sell by hand; then look at the
SPY position: only if it shows 1, sell 1 with a limit at the bid; if -1, buy 1 with a limit at the
ask; if 0, do nothing. The software path is `abort` (above). The index exits are DAY orders: a
share held at 16:00 ET is unprotected overnight; the experiment must end flat the same day.

### Not known until the session (questions the session answers)

Whether SPX delivers a LAST with its own timestamp (tick 45) at market-data type 1 on this account;
the statuses TWS gives a conditional child before and after its parent fills, and whether it sends
an orderStatus for the children when the parent fills; whether the open-order echo carries every
condition field (a false direction, the false condition flags) or omits false booleans; whether
TWS keeps `ocaGroup`/`ocaType` as sent; what TWS does to conditional children when their parent is
cancelled; how fast a price condition fires after the print that meets it and which data it needs;
whether TWS cancels the sibling itself and reports it by an orderStatus; whether a precaution
dialog stops a market order on paper; whether an amendment of a condition's level is answered
with an open-order echo before the order is released.

## The repeatable TLT session (`paper-tlt-session`): defined in code, NOT authorized

The owner's decisions behind it: DECIDED 71, 72, 73 and 75.

**Nothing here may run.** `paper-tlt-session` is a session TYPE: the three experiments above run
once each and never again; this one can run again on another day, under fixed limits, with ONE
approval by the owner per session. Running a session needs the owner's merge of this code after
an independent review, then his approval of that named session: its date, its pinned commit, its
probes in order. The lead reports after every probe; the owner stops the session at any probe
boundary with one word (the next command is then simply not run).

### What the owner accepts at merge

1. **A repeatable session type.** The private config can only name it
   (`orders = "paper-tlt-session"`). Each New York trading day it runs as its own experiment, named
   `paper-tlt-session-<YYYYMMDD>` (`caps.daily_caps`), with its own journal, its own evidence folder
   and its own order-reference prefix. The order session dates ITSELF by its own clock: no
   argument, no config key and no file can point it at another day's journal, so yesterday's
   journal never counts against today and can never be reused. A second session on the same date
   is refused (its journal exists).
2. **The owner's limits (Part B2) as code constants**, with one guard rule added for this type
   only: no BUY (an entry or an amendment of one) at or after 15:00 New York
   (`BUY_AFTER_LATEST_TIME`). The experiments above have no such rule and decide as before.
3. **P9, added by the lead** (below). With it the menu's worst cases add up to 13, one more than
   a session's 12: a session cannot carry every probe; the plan rules refuse a plan above 12.
4. **P4 is named last** (it reads "at the end"), and its second read, an hour later, is a second
   command naming P4 again.
5. **The precaution box is read, never assumed.** P2 runs only when TWS's own configuration answer
   reads "Bypass Order Precautions for API orders" unchecked; every other order probe refuses,
   sending nothing, while it reads unchecked (when TWS does not send the field it is recorded
   absent and the probe goes on, as on 1 December, when it was never read).
6. **P7's exit**: the stop moved to one tick under the bid so that it fires; without a fire, ONE
   limit close at the bid; unfilled, the close cancelled and the stop placed again at its first
   level, then a halt (the owner closes by hand). Its entry is at the ask plus the owner's optional
   `stage3_entry_allowance_ticks` (0 when absent), as for the earlier lifecycle stages.

### The limits (`caps.PAPER_TLT_SESSION`, `tlt_plan.py`)

| Limit | Value |
|---|---|
| Instrument | TLT only; STK; USD; the conId the session resolves |
| Direction, size | long only; one share per order and one net, counting working buys |
| Order value | 150 USD per order |
| Order types, time in force | LMT and STP only (a BUY always a limit; a market order refused); DAY; regular hours |
| Submissions | at most 12 per session; every PLACE_ORDER counts, amendments included; a cancel never counts |
| Per probe | at most its own worst case (the runner refuses more, sending nothing: `ProbeBudgetExceeded`, a halt) |
| A share held | at most 5 minutes, always with a working stop except the seconds of a close (P7, below) |
| Sessions | at most one per New York trading day, each with its own journal and evidence named by its date |
| Time | no probe STARTS at or after 15:00 New York; a probe starts only if its longest run ends by 15:45; an order probe also needs 60 minutes of today's liquid hours left (plus its longest run); no BUY at or after 15:00 (the guard) |
| Halt | the first unknown outcome, missing acknowledgement, unconfirmed cancel, unexpected fill or position disagreement ENDS THE SESSION: nothing is re-sent, nothing is cancelled beyond the probe's own rule, the message tells the owner what to do in TWS first; no further step runs that day |
| Ending | every ending that is not a halt must READ flat with nothing of this client working, else it is turned into a halt (`<PROBE>_NOT_FLAT_AT_END`) |

### A session, step by step

Every command runs ONE step, writes one evidence file in
`<state_dir>/ibkr_paper_orders/paper-tlt-session-<YYYYMMDD>.evidence/` and stops. While it runs, a
marker `<step>.running` sits beside it and is removed only once the evidence is written: a step
that ends without its evidence (a killed process) leaves the marker, and the session is then
ENDED.

1. **The plan, sealed (offline):** `python scripts/ibkr_paper_init_journal.py --session-date
   <YYYY-MM-DD> --probes P1,P3,P5,P4`. It creates that day's journal ONCE with the plan in its
   sealed header (the date, the probes in order, the worst case); an edited header breaks the
   journal's chain. Today's date or a later one; the probes from the menu, in order, each at most
   once, P8 right after P7, P4 last, the worst case within 12.
2. **The build record, the evening before or the morning, before the open:** as for paper-test-3
   (`scripts/ibkr_paper_build_record.py record`), with the record written to
   `<state_dir>/ibkr_paper_orders/paper-tlt-session-<YYYYMMDD>.evidence/build-<commit>.json`.
   Every probe command (P1 to P9, and P4's second read) is REFUSED by the experiment script before
   connecting unless the build it runs from passes the check against that record (the same check,
   the same date rule, the same clean-checkout rule as paper-test-3's order stages).
3. **`session-refusal`** with Read-Only API ON: order mode must refuse; no order frame.
   Repeatable until it passes.
4. **`session-lookups`** with Read-Only API OFF, reads only: the four lookups complete; the
   position read and the session's own fills both zero; no working order of ANY client; a LIVE
   quote with each side at most 3 s old. It records the precaution box and the API log setting as
   TWS reports them. Repeatable until it passes.
5. **The probes, in the plan's order**, one command each, the same plan on every command:
   `python scripts/ibkr_paper_experiment.py P1 --session-date <YYYY-MM-DD> --probes P1,P3,P5,P4`.
   A probe not named is refused; a probe named but not next is refused; a probe that has run is
   refused. A probe that ended with nothing sent (no usable quote, the guard refused, too late,
   the box read unchecked, the owner did not confirm) may run again and stays the next one. A
   restart between probes is the normal case: each probe is a new process and a new session over
   the same journal.
6. **The end:** Read-Only API back ON; the owner confirms in TWS that the account is flat.

`python scripts/ibkr_paper_experiment.py abort` (no plan needed) acts on today's session: it
re-reads first; when the position read and the session's own fills agree on flat it cancels every
working order of this client by its own id; otherwise it never cancels a protective stop or the
parent of one, only the other orders, and ends in a halt; a failed read of the open orders is a
halt that cancels nothing.

Every evidence file ends with the table of the plan's probes (`probe_table`): SHOWN, NOT SHOWN or
FAILED, each with the fields that prove it (P4 after both its reads; P9 with its two lines). Every
probe's evidence holds each frame sent with its time (`frames`), each acknowledgement with its
delay and whether by callback (`callback_ack`), the configuration as read (`config_reads`), the
fill prices of every execution, and the final position, open orders, executions and completed
orders by lookup (`lookups_after`).

### The probes (a fixed menu: `tlt_plan.PROBES`)

| Probe | What is sent | Passes only if | Worst case | What it cannot show |
|---|---|---|---|---|
| P1 | an unfillable bracket: a BUY limit a tenth under the bid, its stop one dollar under that | both acknowledged by callback; the parent cancelled and confirmed; THEN 5 s with nothing sent and nothing read; what TWS did to the child recorded (`child_on_parent_cancel`: every callback in the 5 s, the read after them, who cancelled it); a child still working cancelled only then; all confirmed by a read; nothing executed; flat | 2 | what TWS does to a child of a FILLED parent |
| P2 | (the owner unchecks the box first) one unfillable BUY | the box READ unchecked from TWS's configuration answer; acknowledged by callback within the wait; cancelled and confirmed; nothing executed; flat. A missing acknowledgement is a halt, and its verdict FAILED | 1 | whether a dialog appeared in TWS (only what reached the API) |
| P3 | one unfillable BUY | acknowledged; the session disconnects; a NEW session with the same client id finds it by its reference in the broker's open orders, as this client's, and cancels it by the id found there; confirmed by a read; nothing executed; flat | 1 | a disconnect TWS itself causes; a reconnect after TWS restarts |
| P4 | nothing (reads only) | at the end of the session and again at least an hour later: every order of the session's journal in the day's completed orders, with its reference; every execution an earlier probe recorded in the executions, with its reference; nothing lost between the two reads | 0 | the next day's views |
| P5 | three unfillable BUYs, one after the other | each read back (the broker's open orders) at once and one second after its send, each read's delay and whether the broker's own answer listed it recorded; each cancelled and confirmed before the next | 3 | the lag under load or in a fast market |
| P6 | nothing (the owner places and cancels one unfillable BUY by hand) | the bot sees it in the open orders as another client's; its own cancel path refuses it, sending nothing; after the owner's cancel it is gone; the completed orders read with and without "API only" recorded | 0 | executions of an order by hand (it is unfillable by design); what TWS would answer to a cancel of it (never sent) |
| P7 | the bracket at the ask, the stop moved once; without a fire: one closing limit, then the stop placed again | the stop FIRED (before or after the move) and its fill was reported with its price; position read zero equal to the own fills; nothing of this client working; the completed rows show the entry and the stop Filled; the count exactly as sent | 5 | a stop in a fast market; a partial fill |
| P8 | nothing (inside P7's hold) | six position reads, one every 5 s of the hold, each answered, each one share agreeing with the own fills, each issued within a second of its schedule; the real-clock times and latencies recorded | 0 | timing while orders are being sent |
| P9 | one unfillable BUY | it is cancelled and confirmed Cancelled; then a cancel for the same ENDED order id, a cancel for one UNUSED order id of this client (the control), and after a reconnect the ended order's cancel once more; for each the broker's exact answer as the session receives it (the error code and its text, or none within the wait) and the three reads after it (open orders, completed orders, executions), twice; position zero, nothing working, exactly the one order submitted | 1 | an exit order that ended by a fill; a cancel answered after the wait |

**P1's wait.** During the 5 s the child is a SELL stop with no share behind it. It could only fire
on a fall of more than a tenth within those seconds, which the market-wide halts make practically
impossible; implausible is not impossible, and the read after the wait is what decides: a child
that filled is an unexpected fill, a halt saying the account may be short one share.

**P2 needs the owner's hand.** Before P2 connects the runner prints exactly what to do (Global
Configuration, API, Precautions: uncheck "Bypass Order Precautions for API Orders", Apply) and
waits at the terminal for the word `UNCHECKED`; anything else ends P2 with nothing connected. Then
the session's own configuration read must show the box unchecked (a second, different
configuration answer inside one session poisons it, so the box is read at connect). After P2 the
owner checks the box again; the next order probe reads it.

**P6 needs the owner's hand.** The runner prints the order to place by hand (one share, a limit a
tenth under the bid, DAY) and waits for `PLACED`, reads, then asks him to cancel it by hand and
waits for `CANCELLED`, and reads again. The bot only reads. An order by hand still working at the
end is a halt (cancel it in TWS at once).

**P9, in plain words.** The execution core must decide whether "not found" after a cancel proves
that an exit order ended. It cannot tell a stale read of an ended order from a hidden live order
unless the broker's answers differ. P9 records what the broker answers to a cancel of an order
that ended, beside what it answers to a cancel of an order id that never existed, and whether any
read lists the ended order as working again. Its table carries two lines: "a cancel of an ended
order is answered differently from a cancel of an unknown order: YES, NO or NOT SHOWN", and "an
ended order was listed as working again by a read: YES (which read, when) or NO in N reads".
From the SDK source (`client.cancelOrderProtoBuf`, `decoder.processErrorMsgProtoBuf`): the SDK
sends the cancel and returns; it has no callback of its own that acknowledges a cancel. Its only
local answers are the error callback for that order id with code 504 (not connected) or 515 (the
send failed). Whatever TWS answers arrives as the error callback for that id (code, text) or as
order-status and open-order messages: those are what P9 records. Its cancels pass no guard (they
place nothing), write no journal line and leave the count unchanged; like every cancel each needs
a one-shot permit at the wire (`PaperOrderSession.cancel_ended`, which refuses, sending nothing,
an order of this client that is working or not known to have ended).

### P7 step by step, and the share's five minutes

1. A LIVE quote (each side at most 3 s old); the entry, a BUY limit at the ask, with its stop
   one dollar under it, as one bracket. Not acknowledged by callback: the entry and its stop
   cancelled and confirmed. Not filled within the fill wait: the same, and the probe is NOT SHOWN.
2. Within 15 s of the fill: the stop reported working by an order status naming this client,
   listed working in the broker's own open-orders answer at its price, linked to the entry; the
   position read one share equal to the own fills. A disagreement is a halt; anything else
   missing goes to the close below.
3. The hold, 30 s, looking at the stop's fill every 0.05 s; with P8 named, a position read every
   5 s. Then step 2's check again.
4. The move: a fresh quote, then ONE amendment of the stop to one tick under the bid. Rejected or
   refused: the close below. No acknowledgement: the fire window still runs; no fill in it is a
   halt (`P7_MOVE_OUTCOME_UNKNOWN`), nothing re-sent.
5. The fire: within 20 s of the amendment's frame the stop's fill. Then, reads only (retried up to
   15 s): flat, reconciled, the executions with their prices: `P7_PASSED`. A stop that fires
   earlier (in the hold, or while the close is being prepared) is the same pass.
6. No fire: the close, never a pass. A usable quote read FIRST while the stop still works (none:
   a halt with the stop left working); the stop cancelled and confirmed by a read; ONE limit
   close at that bid, working 10 s. Filled: flat, `P7_STOP_DID_NOT_FIRE`, NOT SHOWN, the session
   goes on. Unfilled: the close cancelled and confirmed, the stop placed again (a new order, no
   parent) at its FIRST level (never at the moved level, which may sit above the market after a
   fall and would sell at once), confirmed working, then a halt: the share is held with it and the
   owner closes it by hand.

Never two SELL orders at once: the stop is confirmed cancelled before the close is sent, and the
close confirmed cancelled before the stop is placed again; the guard refuses a close beside a
working stop. Every way out of P7 by an exception or an interruption goes through
`_P7.secure` first (a SELL of this probe that filled while another SELL of it works: that other
one cancelled and confirmed by a read, else a halt naming it, "CANCEL ORDER n IN THE TWS WINDOW
AT ONCE") and then a halt whose message is built from fresh reads. An interruption (Ctrl-C) prints
that message at once and writes the evidence before the script stops; when even the reads fail
(a second interruption), the message names, from memory, every order the probe sent with its last
known status and, when one SELL has reported a fill, the other SELL to cancel in TWS at once.

The five minutes: from the fill, every wait at its bound, P7's own steps take at most about three
minutes (`tlt_session._p7_worst_hold_seconds`, asserted under the limit in a test), and before the
move the runner checks that the move, the fire window and the whole fallback still fit within
five minutes, else it closes at once (`P7_HOLD_LIMIT`). Only a halt that leaves the share held (no
quote for the close, the close not filled, the stop not restored) hands the five minutes to the
owner.

### Halts, endings and what the owner does

Every message is `<RESULT>: <cause>. Now: <state as read>. <what to do>`. A halt's "what to do"
is the TWS-first procedure below; an ending that reads flat says "Nothing to do in TWS; confirm
there that the position is zero and no order of this session is working".

| Result | Kind |
|---|---|
| `SESSION_REFUSAL_FAILED`, `SESSION_LOOKUPS_NOT_FLAT`, `SESSION_LOOKUPS_QUOTE_NOT_USABLE`, `SESSION_LOOKUPS_FAILED`, `SESSION_REFUSAL_INTERRUPTED`, `SESSION_LOOKUPS_INTERRUPTED` | a session check not passed; nothing sent; it may run again (settle the account in TWS first if it is not flat) |
| `<P>_NO_USABLE_QUOTE`, `<P>_REFUSED` (nothing sent), `<P>_TOO_LATE`, `<P>_PRECAUTIONS_UNCHECKED`, `P2_OWNER_DID_NOT_CONFIRM`, `P2_PRECAUTIONS_NOT_UNCHECKED_AS_READ`, `P6_NOT_PLACED`, `<P>_INTERRUPTED` before any order frame or journal line | nothing sent; the probe may run again |
| `<P>_ACK_UNKNOWN`, `<P>_PARTIAL_BRACKET_PARENT_CANCEL_REQUESTED`, `<P>_UNEXPECTED_FILL`, `<P>_CANCEL_NOT_CONFIRMED_BY_READ`, `P1_PARENT_NOT_CONFIRMED_CANCELLED`, `P7_ENTRY_NOT_CONFIRMED_CANCELLED`, `P3_ORDER_NOT_FOUND_AFTER_RECONNECT`, `P3_NOT_OWN_AFTER_RECONNECT` (names the order to cancel), `P4_NOT_FLAT`, `P6_NOT_FLAT`, `P6_MANUAL_ORDER_STILL_WORKING`, `P7_POSITION_DISAGREEMENT`, `P7_MOVE_OUTCOME_UNKNOWN`, `P7_CLOSE_NO_QUOTE`, `P7_STOP_CANCEL_NOT_CONFIRMED`, `P7_CLOSE_OUTCOME_UNKNOWN`, `P7_CLOSE_REFUSED`, `P7_CLOSE_REJECTED`, `P7_CLOSE_NOT_FILLED`, `P7_PROTECTION_NOT_RESTORED`, `P7_SELL_NOT_CONFIRMED_CANCELLED`, `<P>_INTERRUPTED` after an order frame, `<P>_NOT_FLAT_AT_END`, `ABORT_STOP_LEFT_WORKING`, `ABORT_NOT_FLAT_NO_STOP`, `ABORT_SHORT_POSITION`, `ABORT_ORDERS_NOT_READ`, `ABORT_INTERRUPTED` after a cancel frame | halt: the session is ENDED |
| `<P>_ACK_NOT_BY_CALLBACK`, `<P>_REJECTED`, `<P>_FAILED`, `P3_NOT_WORKING_AFTER_RECONNECT`, `P4_FIRST_READ_INCOMPLETE`, `P4_SECOND_READ_INCOMPLETE`, `P6_NOT_SEEN`, `P7_ENTRY_NOT_FILLED`, `P7_PROTECTION_UNCONFIRMED`, `P7_PROTECTION_LOST`, `P7_HOLD_LIMIT`, `P7_MOVE_NO_QUOTE`, `P7_MOVE_REJECTED`, `P7_MOVE_REFUSED`, `P7_STOP_DID_NOT_FIRE`, `P7_NOT_CLEAN`, `P9_RECORD_INCOMPLETE` | ending: read flat with nothing working (else a halt); the probe is done (FAILED or NOT SHOWN) and the session may go on |

**The TWS-first procedure** (every halt; the independent review's B4: no step adds delay before
a cancel that matters):

> This script sends nothing more. In the TWS window, FIRST: (1) if a SELL of this session (its
> stop or a closing limit) shows Filled while another SELL of this session still shows working,
> cancel that other one at once: it would sell a share that is no longer held. (2) While a closing
> limit of this session shows working or PendingCancel, do not sell by hand; wait until it shows
> Cancelled or Filled. (3) Look at the position there. If it shows 0: cancel at once every order
> of this session still working there, and do not sell. Only if it shows 1: sell 1 there with a
> limit at the bid (lower it a tick at a time until it fills); the moment your sale shows Filled,
> cancel this session's stop in the TWS window at once (it would sell a share you no longer
> hold); if the stop shows Filled while your sale still rests, cancel your sale at once. If it
> shows -1 (for any reason): cancel every working order of this session there, then buy 1 with a
> limit at the ask (raise it a tick at a time until it fills). (4) Only afterwards, to check, run
> abort: it re-reads and never cancels a stop while a share is held. The session is ENDED: no
> further probe runs today.

A halt that names an order adds "CANCEL ORDER n IN THE TWS WINDOW AT ONCE" to its cause. Unlike
the procedure printed for `paper-test-1` and `paper-test-2`, abort never comes before the stop's
cancel after a sale by hand.

### What a session does NOT show

A lost acknowledgement provoked on purpose (it cannot be provoked safely) and a broker-side expiry
(deferred by the owner, DECIDED 61): neither is a probe. Also not shown: anything outside regular
hours or overnight; a partial fill; a stop in a fast market; behaviour after TWS restarts; the
product's own path (the runtime, the mapping and the gateway are not used: the probes are scripted
at the order adapter, as the experiments' stages are); executions of an order placed by hand
(P6's is unfillable); what TWS shows on its own screen (only what reaches the API).

### Not known until a session (the questions a session answers)

What TWS itself does to a bracket's child when its parent is cancelled, and when (P1); whether an
acknowledgement arrives with the precaution box unchecked, and whether TWS's configuration answer
carries the box at all (P2, every probe's `config_reads`); whether an order keeps this client's
id across a reconnect and whether TWS keeps it working (P3); how long the day's completed orders
and executions keep the session's rows (P4); how soon an open-orders read lists a new order (P5);
whether another client's order appears in the bot's reads, and whether "API only" hides it from
the completed orders (P6); whether a stop one tick under the bid fires within the window, how its
fill is reported and how soon the position read follows (P7, P8); what the broker answers to a
cancel of an order that ended, beside a cancel of an id that never existed, and whether an ended
order is ever listed as working again (P9).

## Emergency stop

- **The TWS window is the source of truth.** Check the TLT position and the working TLT orders
  there before any manual order or cancel. Sell only if TWS shows 1; cancel only orders you can
  see working in TWS. Never act on this script's numbers when they disagree with TWS.
- **Not known to cancel anything (unverified):** disconnecting the client, killing the script, or
  turning Read-Only API back ON. Working orders may stay live in TWS after any of these. The
  halt file only affects a coordinator that is still running (stage 3): it stops new entries and
  amendments and cancels working entries, not the stop or a placed close.
- **The certain stop:** in the paper Trader Workstation window, cancel every working TLT order of
  the experiment that you can see working there (Orders / Activity panel, right-click, Cancel),
  and while any TLT closing limit of this experiment shows working or PendingCancel in the TWS
  window (whoever cancelled it), do not sell by hand and do nothing more; wait until it shows
  Cancelled or Filled. Then look at the TLT position in TWS: only if it shows 1, sell 1 with a limit at the bid; if it
  shows 0, do not sell. Confirm in the Portfolio that TLT is 0.
- **The software path:** `python scripts/ibkr_paper_experiment.py abort` re-reads the position
  and the experiment's own fills first. When they agree on flat it cancels every working order of
  this client by its own order id (never a global cancel). Otherwise it cancels no protective stop
  (nor the parent of one), only the other orders, and reports `ABORT_STOP_LEFT_WORKING` (or
  `ABORT_NOT_FLAT_NO_STOP` when no stop is working), counting the cancels it asked for apart from
  those a later read confirmed. It works
  even when the journal is unknown. It does not close a position: only if the TWS window shows 1
  TLT, sell it there (a limit at the bid), then run `abort` at once; if it then reports the stop
  left working while TWS shows 0, cancel that stop in TWS yourself.
- **The close.** The protective stop is DAY: it expires at 16:00 ET and a share held overnight is
  unprotected; nothing can be placed after 16:00 ET. The experiment must end flat the same day.
  **If the share is not closed by 15:30 ET** (the script reports the close within about two
  minutes, normally `STAGE3_CLOSE_NOT_FILLED` with the stop working): in TWS cancel any resting
  closing limit you can see working; while any TLT closing limit of this experiment shows working
  or PendingCancel in the TWS window (whoever cancelled it), do not sell by hand and do nothing
  more; wait until it shows Cancelled or Filled; then look at the TLT position there: only if it shows 1,
  sell 1 with a limit at the bid (lower it a tick at a time until it fills); if it shows 0, do
  not sell. Confirm 0 before 16:00 ET, run `abort`, and record what you did beside the evidence.

## Execution-core change it needs

`ExecutionConfig.protective_tif` (default GTC). Stage 3 sets DAY; the DAY-only cap refuses GTC
(`TIF_NOT_ALLOWED`).

For the owner's exit decision, two additive options whose defaults leave every other mode
unchanged (`tests/test_exit_order_life.py`):

- `exit_price_policy`: `"COLLAR"` (default: a SELL exit at the bid less the policy collar) or
  `"TOUCH"` (a SELL exit at the bid snapped up, a BUY exit at the ask snapped down).
- `exit_validity_seconds` (default None): an exit still working that long after it was sent is
  cancelled by `sync` with broker confirmation; confirmed unfilled it ends CANCELLED with
  `EXIT_UNFILLED_CANCELLED`. Any exit that ends without flattening the idea after its stop was
  cancelled for it (cancelled, rejected, refused or failed with nothing sent) gets the stop placed
  again, once, under a new ref (`store.set_stop_ref`); nothing is placed while any exit of the idea
  is working, recorded, unresolved or cancel-unconfirmed. An unconfirmed cancel opens
  `EXIT_CANCEL_UNCONFIRMED`. In this mode an exit of unknown outcome is never resent
  (`EXIT_OUTCOME_UNKNOWN`).
- `exit_price_policy="TOUCH"` without `exit_validity_seconds` is refused when the
  `ExecutionConfig` is built: the never-resend rule and the stop placed again belong to the
  bounded mode.
- In touch mode the exit is priced again after the netting (`EXIT_REQUOTE_SECONDS`), from a
  quote whose age is measured after the read; no usable quote: not sent (`EXIT_WITHOUT_QUOTE`,
  `AFTER_NETTING`).

## Stage 3 close: known limits

- **No protection while a closing limit works.** The caps allow no stop beside a closing limit
  for the one share (two working sells could both fill), and there is no one-cancels-other link
  between a standalone stop and a closing limit here (that would be new session, guard and wire
  support). So for up to `CLOSE_WAIT_SECONDS` plus the confirmations, per attempt, the share's
  only working order is the closing limit (see "When the share has no working stop").
- **The price sent is the bid read after the stop is out of the way**, at most
  `EXIT_REQUOTE_SECONDS` plus one bounded sample before the submission; the limit then still
  travels to the broker (the acknowledgement wait). If the bid falls in that time the limit rests
  and is cancelled after 10 s.
- **A bounded quote sample is never instant.** Each read opens a stream and ends about 1 s
  (`stream_settle_seconds`) after the last new tick type, so a side that did not change during the
  sample is already about 1 s old when observed. The 3 s limit leaves about 2 s of margin; a quiet
  book retries (reads only) or ends `STAGE3_CLOSE_NO_QUOTE`.
- **Only the plain stop is placed again**: an idea with a target, a backstop or a reference-series
  stop is left unprotected for a human (not the case in stage 3). A stop placed again whose
  acknowledgement is lost, or that the broker rejects, is never resent. Nothing is placed beside a
  closing limit of unknown outcome.
- **No automatic recovery after a crash.** Stage 3 cannot be repeated once it submitted, and no
  script runs the coordinator's `recover` on its store. After a TWS disconnect or a process death
  during the close, the orders at TWS stay as they were (DAY): the owner follows the printed
  message, or the TWS procedure and `abort`. `abort` re-reads first: with a share held it cancels
  only the closing limit and leaves any stop; it never places a stop.
- **The stop placed again is DAY** like every order here: a share held at 16:00 ET is unprotected
  overnight. The experiment must end flat the same day.

## What the 13 November run showed

Facts only (paper account, TWS server version 226, ibapi 1052.1):

- Stages 0 and 1 passed. Stage 2 placed its bracket (order 1, BUY 1 TLT LMT, transmit false;
  order 2, SELL 1 TLT STP, its child, transmit true). TWS accepted both: a later read-only lookup
  shows them with this client's id, the experiment's references, the parent link and permanent
  ids. Neither was acknowledged to the client (no open-order or status callback naming this
  client) within the 5 s wait, so the stage ended with `OrderOutcomeUnknown`; nothing was
  cancelled or re-sent by the script. The owner cancelled the parent in TWS; TWS cancelled the
  child with it. Nothing filled; the account is flat. Why no acknowledgement arrived is not
  established (see `orchestration/reviews/STAGE2_ACK_INVESTIGATION.md`).
- What exists since: after the acknowledgement wait the session makes a bounded read-only
  reconciliation (open orders of every client, completed orders, executions; no order or cancel
  frame) and labels each order (`WORKING`, `AT_BROKER_NOT_WORKING`, `EXECUTED`, `REJECTED`,
  `FINAL:<status>`, `FOREIGN_CLIENT_ROW`, `NOT_FOUND`); `OrderOutcomeUnknown` is still raised.
  Every stage and `abort` write `session_diagnostics` (each send and callback with its time, the
  protobuf order messages as field presence, error callbacks, internal errors, ignored-row counts)
  on every ending, a failed connect included. Stage 2 reports each order as read after its cancels
  and says "cancelled" only when a later read shows it gone from open orders and Cancelled in
  completed orders.
- To be recorded before any further run: the TWS setting "Bypass Order Precautions for API
  orders" (Global Configuration > API > Precautions), and the TWS API message log switched on
  ("Create API message log file", logging level Detail).

### Design items for a next experiment (defined in code as `paper-test-2`, NOT authorized; see its runbook)

- A single unfillable order (a BUY LMT far below the bid, transmitted on its own) whose
  open-order and order-status rows must arrive BY CALLBACK, naming this client, within the wait
  (a reconciliation does not count), and which is then cancelled with confirmation, before any
  bracket or fillable order is sent.
- The first fillable stage verifies the protective stop's acceptance and behaviour AFTER the
  parent entry fills: which callback shows it (the child's order status, then an open-orders
  read), with which status and within what time, beside the position read and the experiment's
  own fills.

## Known limits of the acknowledgement handling

- An own order from an EARLIER process whose open-order message carries no client id is treated
  as another client's (conservative: only an order this session itself sent, with the same id,
  reference and contract, is adopted without a client id). `abort` then cannot cancel it; the
  owner cancels it in TWS.
- An order TWS reports as PreSubmitted is labelled `WORKING` by the reconciliation even if it is
  in fact held at TWS; stage 2 then cancels it, which is harmless.

## Not modelled relative to the real broker

- Whether TWS honours an explicit protobuf `transmit=false`. The SDK omits a false bool, and TWS's
  default for an absent field is undocumented.
- Whether untransmitted orders appear in open orders.
- How a real child rejection affects its held parent.
- Stops that report PreSubmitted while active. The coordinator never infers an entry fill from
  its child (`ENTRY_STATE_UNKNOWN`: at IBKR a child is PreSubmitted before the parent fills and
  may stay so after). A PreSubmitted stop is confirmed as protection only once the parent's own
  fills are applied (`coordinator.py` `_maintain_protection`, `reconcile.py`); until then the
  position reads UNPROTECTED.
- Execution corrections (execId suffix revisions).
- Commission arriving before or after its execution.
- `openOrder` rows without an account. These are treated as foreign and poison the session.
- Order-id gaps from other clients.
- Real error codes and text for rejections, beyond 201, 202, 161, 10147 and 321.
- Real visibility lag.
- Margin and what-if.
- Market-data entitlement on the order path.
- Price-management algorithms.
- Positions that lag executions (the guard refuses on a disagreement; the lag is measured in
  stage 3).
- Execution corrections (a new execId for the same fill) would count twice in the session's own
  figure; the result is a disagreement, so a refusal.
