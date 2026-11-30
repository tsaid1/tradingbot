# Sprint 1.2A — TKL signal interpreter and versioned source events

**Status:** offline, deterministic, advisory. The interpreter authorizes nothing; every action it emits is decided by `validator.py` through the Sprint 1.1 replay coordinator, which also owns sizing and the journal. **Live execution is impossible** in this code. No subscriber text ships in the repository; all fixtures are invented.

## 1. Versioned source-event interface (`src/tradingbot/source_events.py`)

`SourcePost` (schema `1.2`) is what the Source Integration Agent produces from the G0 feed. It is the only object the interpreter reads. Rules come from `docs/research/G0_EVENT_SCHEMA.md`.

| Field | Meaning | Expected from the Source Agent |
|---|---|---|
| `source_id` | Root of the edit chain: the logical post | First element of `edit_history_ids`, never the current ID |
| `post_id`, `revision` | This version and its position in the chain (1 = original) | An edit is revision 2 under the **same** `source_id` |
| `published_at` | Original publication, UTC | API `created_at` for revision 1; snowflake time of the root ID otherwise |
| `revised_at` | The edit's own time (revision > 1) | API `created_at` of the edited version |
| `received_at` | Receipt by the poll, or archive time | Real receipt for live posts; archive time otherwise (not a latency) |
| `provenance` | `LIVE_API_USER_CONTEXT`, `ARCHIVE_API_USER_CONTEXT`, `MANUAL`, `SYNTHETIC` | Live vs backfill decides how replay sets `now` |
| `author_id`, `verified_author` | Author as returned; equality with the expected account **and** the pinned timeline endpoint | Not cryptographic proof; the adapter validates session and endpoint |
| `text`, `text_complete` | Full body (long-post field when present); completeness per the archive rule | Retweets are never complete; non-retweet ellipsis without a long body is truncated |
| `is_repost` | Retweet | From `referenced_tweets.type == retweeted` |
| `conversation_id`, `links` | Thread root and quoted / replied-to / retweeted post IDs with a `text_available` flag | Quoted text is **not** in the archive; fetch it or leave the flag false |
| `media` | Media keys, type, URL, local file, optional hash | Charts may carry the instruction; `text_complete` says nothing about them |

Helpers: `to_replay_source()` (trusted metadata, `post_hash` = SHA-256 of the exact text), `to_legacy_source_event()` (Sprint 1 demo pipeline; refuses unverified authors, incomplete text, reposts and edits, because that pipeline has no provenance fields of its own), `from_g0_record()` (the archive mapping, tested on synthetic records), `coerce_source_posts()` (normalises adapter output). The model forbids extra fields, so no sizing or routing can ride on a source event.

**Source Agent adapter contract.** `historical_inputs(start, end)` yields, for posts published in `[start, end)`, items that are `SourcePost` instances, schema-1.2 dicts, or raw G0 archive records, in any order; the consumer runs them through `coerce_source_posts()` (which sorts by publication time) and `tests/test_source_agent_compat.py::check_historical_inputs` states the exact requirements (schema version, paid provenance, aware timestamps, revision/`revised_at` consistency, author verification, hash of the exact text). The adapter is not in this repository yet; the test uses a synthetic stand-in with every accepted shape, and the Source Agent can run the same check against the real adapter without sharing paid text.

## 2. Interpreter (`src/tradingbot/tkl_interpreter.py`)

`TklInterpreter.interpret(post)` is pure: it reads the context as of `post.published_at` and returns an `InterpretedPost` with a `ParsedPost` (zero or more `TradeAction` children, unchanged Sprint 1.1 schema) and one `Classification` per clause. `observe()` advances the context afterwards; `ingest()` does both.

**Clauses.** Text is split into sentences, then a sentence is cut before a second action verb ("adding to our long at X **and** raising our stop to Y"). Bare level lines ("Stop: 86. Target: 95.") attach to the instruction before them.

**Classes and what they become.**

| Message class | Tense | `TradeAction` | Gateway result |
|---|---|---|---|
| OPEN, ADD, REDUCE, CLOSE, MODIFY | present | same action, `CURRENT` | preflight, may APPROVE |
| CONDITIONAL ("if", "should", "once", "on a break of", "will exit if") | future | underlying action, `CONDITIONAL` | HOLD |
| EXIT_ANNOUNCEMENT (fresh "we have closed / taken profits on ..." from a source-eligible post, uniquely matching an open follower position, no recap or stop-triggered wording) | past | CLOSE or REDUCE, `CURRENT`, reduce-only | preflight (freshness, quote, position), may APPROVE |
| RETROSPECTIVE (recaps: "yesterday", "earlier this week", "in April", "average", "times"; stop-triggered: "stopped out", "our stop was hit"; position statements "we are long X from Y"; any past-tense exit with no unique open follower position) | past | reported action, `HISTORICAL` | RECONCILE, no order |
| CANCEL ("no longer looking to", "cancelling") | present | `NO_TRADE` | NO_TRADE; pending intent withdrawn in context |
| COMMENTARY ("we remain", "could", "expect", forecasts without an instruction) | present | `NO_TRADE`, `COMMENTARY` | NO_TRADE |
| POSITION_SUMMARY ("Current positions:", listed positions) | present | single `NO_TRADE`, `COMMENTARY` | NO_TRADE |

Tense is decided per clause from the verb form. A bare participle in the publisher's headline style ("Stop raised to 90") is a current instruction; "we have raised our stop" is a report.

**Exit announcements.** The publisher announces most exits after the fact ("We have closed our $TLT long at $94.10 for a +6.3% gain"). Such a clause becomes an `EXIT_ANNOUNCEMENT`, a `CURRENT` reduce-only CLOSE or REDUCE candidate, only when all of these hold: the post is source-eligible (verified author, revision 1, complete, not a repost: exactly the gateway's `gate_source` rule), the clause contains no recap marker (dates, "yesterday", "earlier this week", "average", "times", "recap", ...) and no stop-triggered wording, and the context resolves the asset to at least one open follower position. Exactly one match gives a clean candidate; several keep the ambiguity, which the gateway holds. The canonical validator then applies freshness, quote and position checks and the coordinator fills reduce-only. Recaps and stop-triggered reports ("stopped out", "our stop was hit") stay `RETROSPECTIVE` and reconcile: a broker-side protective stop may already have fired, so the follower's book must be checked against the broker, never assumed. A bare headline line ("Long $TLT at 88.50") without an entry verb is flagged ambiguous because it could equally be a summary line.

**Price roles.** ENTRY, STOP, TARGET, EXIT, TRIGGER, REFERENCE, PNL_PERCENT, assigned from the words before each number. Only ENTRY, STOP, TARGET and the reduction fraction reach the `TradeAction`; the rest are evaluation detail.

**Instruments.** An explicitly named ticker (`$TLT`, or a known ETF symbol) becomes an `Instrument` with `TRADED_CONTRACT` price basis. Index, spot and futures names (S&P 500, gold, natural gas, oil, Bitcoin, ...) become a source series (`SPX`, `GOLD`, `NATGAS`, `WTI`, `BTC`, ...) with **no** instrument, so the gateway holds them. The interpreter never maps a series to an ETF. A clause naming both a series and a ticker is ambiguous.

**`$NATGAS`: a dollar sign before the natural gas name.** `$NATGAS`, in any case (`$natgas`, `$NatGas`) and as a whole token, names natural gas (`NATGAS`) exactly as the bare name "natgas" does. This is the only series a dollar sign may precede: the eligible names are the explicit list `CASHTAG_SERIES_NAMES = {"natgas"}`, not derived from `SERIES`, so a series added later is not enabled by it. Every other series name after a dollar sign keeps main's reading, no market (`ASSET_UNRESOLVED`): `$SILVER`, `$COPPER`, `$BITCOIN`, `$ETHEREUM`, `$NASDAQ`, `$RUSSELL`, and so also `$RUSSELL 2000` and `$NASDAQ 100`, whose number can therefore never become a stop. The rule reads the market only: numbers, verbs and clause splits are as before. What else holds, all pinned in `tests/test_interpreter_cashtag_series.py`:

- *Tickers.* A dollar-sign token of one to five capitals stays a ticker as before (a US ticker has at most five letters, and a short name may be a company or fund): `$DOW` and `$OIL` are equities, while `$GOLD`, `$SPX`, `$BTC`, `$WTI` and `$VIX` read as the series only because the ticker equals the series code. Lower-case short forms such as `$gold` and `$oil` stay unresolved.
- *Whole token.* `$NATGASX`, `$NATGAS2`, `abc$NATGAS`, `$$NATGAS` and `$natural gas` name no market.
- *Wrong markets kept from main.* `$NAT GAS` and `$NAT-GAS` give the equity NAT, `$DOW JONES` gives DOW and `$S&P 500` gives S, with no ambiguity, on main and here: the ticker pattern takes the short prefix and the series names refuse a dollar sign before them. These are known wrong readings, not intended behaviour; correcting them changes posts without `$NATGAS` and is a separate change. Likewise a dollar-sign series that is not read is invisible: "long `$NATGAS` and `$SILVER`" reads NATGAS alone, as "natgas and `$SILVER`" does on main.
- *A fund in the same clause.* `$NATGAS` and the fund `$UNG` (or bare `UNG`) in one clause, in either order or in brackets, give `MIXED_SERIES_AND_TICKER`, and the gateway holds the action. A clause that names `$NATGAS` alone keeps it even when another sentence names the fund.
- *Carried markets.* A clause without a market takes the last market named in its post, including one named only in commentary and without that clause's ambiguity. So a commentary `$NATGAS` mention is carried to the later market-less clauses (and can take a stop change off a ticker named earlier), and a fund named after the series and before a market-less instruction becomes that instruction's market ("`$NATGAS` update. `$UNG` lagged. We are now long at ..." opens UNG, with no ambiguity, on main and here).
- *Exits and market reports.* A past-tense exit ("We have closed our `$NATGAS` long", "We are out of `$NATGAS`") and a report of the market's own close ("`$NATGAS` closed 2% higher.", "`$NATGAS` closed at ... yesterday.") are read as the publisher's exit of an open natural gas idea and close it in the publisher's book, as the bare name already does on main; the real exit that follows then gets `NO_OPEN_IDEA_IN_CONTEXT`.
- *Newly held instructions.* A ticker instruction that also mentions `$NATGAS` is now held (`MIXED_SERIES_AND_TICKER`), exits included ("Closing our `$UNG` long at ..., rotating into `$NATGAS`."), where main read it on the ticker alone.
- *Ambiguous openings in the book.* An ambiguous opening is still recorded in the publisher's book: under the ticker for `MIXED_SERIES_AND_TICKER`, and under the first code in `SERIES` order for `MULTIPLE_SERIES_IN_CLAUSE` ("long gold at ... while `$NATGAS` fades" records a natural gas idea).
- *Verb phrases.* The verb phrases that hold a market inside them (`ASSET_TOKEN`, and the ticker slot of the stop-change verb) still accept a ticker of one to five capitals or a bare name only, so "Buying `$NATGAS` at ...", "Long `$NATGAS` at ...", "Moving our `$NATGAS` stop to ..." and "Cutting our `$NATGAS` long." stay commentary. Widening them would change which clauses are instructions and is a separate, separately measured change.
- *Hold switch.* With `hold_possibly_not_own_entries` on, a natural gas question ("`$NATGAS`: are we adding to the long here?") is not detected as a question and reads as an addition; the question form accepts a ticker of one to five capitals before the colon. The bare name is not detected either.
- *Mapping.* The mapping is unchanged: the shipped `config/instrument_mapping.toml` has no natural gas entry (`test_the_shipped_mapping_has_no_natural_gas_entry`), and a `NATGAS` action has no instrument, so it holds as any unmapped family does.

**Point-in-time context.** `PointInTimeContext` is the interpreter's view of the publisher's book, keyed by idea IDs that match the coordinator's (`source_id:action_id`). Every lookup is filtered by `as_of = post.published_at`: an idea opened later, or closed later, is invisible, so a post is always interpreted against the state that existed when it was published, whatever has been ingested since. Only **source-eligible** posts advance the context, and eligibility is decided by the gateway's own `gate_source` (`TklInterpreter.is_source_eligible`): unverified authors, edits (including an original whose edit was seen earlier), reposts, truncated text and timestamp faults are interpreted but never remembered, whether or not execution was attempted. References resolve to exactly one open idea; none or several is an ambiguity. A second open on the same side of an asset already open is flagged.

**Mixed summary posts.** Clauses are classified individually first. Summary headers ("Current positions:") and listed-position lines ("Long $TLT (entry 88.50)") are collected into one `POSITION_SUMMARY`; an explicit OPEN, CLOSE, REDUCE or MODIFY in the same post is still emitted and still reaches the gateway.

**Linked actions.** Actions from the same sentence on the same asset form one atomic group (ADD + MODIFY, CLOSE + OPEN reversal), so the coordinator applies all or none.

**Replay runner.** `replay_posts(posts, coordinator, interpreter, quotes_for, lag_seconds=)` sorts by publication time, interprets, authorizes and fills through `PaperEventReplay.process`, then advances the context. `now` is the real receipt time for live posts and `published_at + lag_seconds` otherwise, because archive receipt times are not latencies.

**AI backend.** `TklInterpreter(backend=..., external_processing_permitted=False)` accepts any `StructuredBackend` (for example `post_interpreters.OpenAIPostInterpreter`). Paid provenance (`LIVE_*`, `ARCHIVE_*`) raises `PermissionError` unless the caller passes `external_processing_permitted=True`, which the product owner may do only after the publisher's usage permission (spec D-07) is recorded. Synthetic and manual posts may use the backend. The deterministic path is the default and the only one exercised by the scenarios.

## 3. Scenarios (`tests/test_tkl_scenarios.py`, all synthetic)

- **TLT lifecycle:** open with levels on separate lines → add plus stop raise in one post (atomic) → half off → close the rest → past-tense confirmation (RECONCILE, no order) → position summary (no order) → replay of the close is a duplicate. Same results when the posts are fed out of order.
- **S&P reversal:** at index level every leg holds (`ORDERABLE_INSTRUMENT_MISSING`) while still being classified CLOSE + OPEN; with `$SPY` both legs fill atomically, and a reversal whose open leg is invalid changes nothing.
- **Staged partial exits:** quarter, then half of the remainder, then a third that is not an integer number of units (held), then the rest; the retrospective summary reconciles.
- **Natural-gas conditional exit:** position statement reconciles, the condition holds, the cancellation withdraws it, a present-tense exit on a non-orderable series holds, the past-tense exit reconciles. No order anywhere.
- **Provenance:** truncated, reposted and unverified posts fail closed; a truncated post completed later executes exactly once; archive posts replay at publication time plus the measured lag.

## 4. Unresolved risks

1. **Exit announcements rely on wording and context, not on a timestamp.** A fresh "we have closed" becomes a reduce-only candidate; a recap marker or stop-triggered wording keeps it a report. Phrasings outside both lexicons fall back to RETROSPECTIVE (no order), so recall on real announcements is unmeasured until the holdout is labelled. The gateway's 90-second source-age rule is the only time bound.
2. **Most instructions are quoted at index or spot level.** They hold by design until the product owner approves a source-to-contract mapping policy.
3. **The grammar is synthetic-validated only.** Accuracy on the real archive needs the Sprint 1.2 holdout labelled independently; a phrasing outside the lexicon degrades to COMMENTARY (fail closed), never to a wrong order, but recall is unknown.
4. **Quoted posts, threads and charts** are context the interpreter does not see; the Source Agent must resolve quoted text or flag it, and chart-only instructions remain invisible.
5. **The context is the interpreter's belief, not the broker's book.** It resolves references for the publisher's positions even when the coordinator held the open; those follow-ups then hold at the gateway (`REFERENCED_ACTIVE_IDEA_NOT_FOUND`), which is correct but means the two views can drift and need reconciliation reporting.
