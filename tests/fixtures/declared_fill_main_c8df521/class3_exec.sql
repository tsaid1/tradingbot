BEGIN TRANSACTION;
CREATE TABLE exec_exceptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    idea_id TEXT,
    order_ref TEXT,
    detail TEXT NOT NULL,
    resolved_at TEXT
);
INSERT INTO "exec_exceptions" VALUES(1,'2026-03-02T15:00:05+00:00','HELD_WITHOUT_WORKING_STOP','p1:open',NULL,'2 of 4 ZZQ held by p1:open WITHOUT a working stop (the bot''s stop covers 2). 2 may still be sold by: TB-a914f2fcbc16079e1377 (2 unfilled, outcome unknown: never sent again under its ref). A resting or unresolved exit commits shares but protects none of them, and a sale by hand beside it can leave the account short by up to 2: cancel it at the broker first. Once you have checked that no client has it at the broker, with the position intact, release it: RELEASE TB-a914f2fcbc16079e1377 ABSENT_AT_BROKER_ALL_CLIENTS. In this contract the broker holds 2 ZZQ; the bot''s working orders there, of every idea, may still sell 4 of them (stops and targets: p1:open 2; exits: 2), so 0 could be sold by hand without an order of the bot''s selling them too: selling more by hand can leave the account short. The broker holds 2 where the ledger of this contract''s ideas holds 4: if you sold by hand, attribute that sale by its execution id to the idea it was for (ATTRIBUTE <idea> <exec_id>=<quantity>,...) rather than selling again. If you sell by hand, attribute it: ATTRIBUTE p1:open <exec_id>=<quantity>,.... Resolves when the bot''s stop covers every share held, or when the idea is flat.','2026-03-02T15:00:20+00:00');
INSERT INTO "exec_exceptions" VALUES(2,'2026-03-02T15:00:10+00:00','UNKNOWN_OUTCOME_EXIT_NOT_RESENT','p1:open','TB-a914f2fcbc16079e1377','2 of 4 ZZQ held by p1:open may still be sold by the unresolved order TB-a914f2fcbc16079e1377; a sale by hand while it may still work can leave the account short by up to 2. Action: find it at the broker for every client (completed orders included) and cancel it there if it works: once the broker shows it ended, the bot places its stop and sends the publisher''s exit once more under TB-a914f2fcbc16079e1377.R1 if that exit still applies. If no client has it and the position is intact: RELEASE TB-a914f2fcbc16079e1377 ABSENT_AT_BROKER_ALL_CLIENTS. If you sell by hand, cancel it first, then attribute your execution: ATTRIBUTE p1:open <exec_id>=<quantity>,.... REDUCE 2 (TB-a914f2fcbc16079e1377), 2 unfilled, sent 2026-03-02T15:00:00+00:00: its acknowledgement was lost and the broker shows no trace of it. The bot asked the broker to cancel it 1 time(s) (last answer: failed: invented: the cancel request of the alder desk failed); it asks again after each new run of 3 no-trace lookups over 10 s, at most 3 times in all. Rule R: it is never sent again under this reference (''not found'', elapsed time and an unchanged position do not prove that it ended); it counts as working for its 2: no stop of the bot''s is sized beside it, and a later publisher exit that with it could exceed what is held is refused. Shares without a working stop have their own alert (HELD_WITHOUT_WORKING_STOP). New exposure in this instrument is blocked. Resolves when the broker shows the order (adopted), on that release, or when you settle it.','2026-03-02T15:00:15+00:00');
INSERT INTO "exec_exceptions" VALUES(3,'2026-03-02T15:00:10+00:00','UNPROTECTED_POSITION','p1:open','TB-9fa95bd5b57815dc9409.STP','ledger holds 4 (2 not committed to exits); working stop covers 2 (Submitted); BROKER_POSITION_DIFFERS: broker holds 2 in STK:ZZQ:-:-:-:125688064, ledger 4; cover is never sized above what both show (0) and never reduced below 2 (a position read alone never reduces cover; 1 consecutive reads so far); anything held beyond the ledger is left uncovered','2026-03-02T15:00:20+00:00');
INSERT INTO "exec_exceptions" VALUES(4,'2026-03-02T15:00:15+00:00','OPERATOR_SETTLEMENT_UNVERIFIED','p1:open','TB-a914f2fcbc16079e1377','operator request inv-rq-main settled TB-a914f2fcbc16079e1377 as FILLED; new exposure in this contract stays blocked until a full broker sync and reconciliation show it clean','2026-03-02T15:00:20+00:00');
INSERT INTO "exec_exceptions" VALUES(5,'2026-03-02T15:00:30+00:00','OPERATOR_SETTLEMENT_UNVERIFIED','p1:open','TB-a914f2fcbc16079e1377','the broker shows 1 of the 2 declared for TB-a914f2fcbc16079e1377; the remaining 1 stays counted and the contract blocked until it is evidenced or the settlement corrected',NULL);
CREATE TABLE exec_fills (
    exec_id TEXT PRIMARY KEY,
    order_ref TEXT NOT NULL,
    idea_id TEXT NOT NULL,
    role TEXT NOT NULL,
    side TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    price TEXT NOT NULL,
    executed_at TEXT NOT NULL
, declared_quantity INTEGER, declared_state TEXT);
INSERT INTO "exec_fills" VALUES('SIM-00001-01','TB-9fa95bd5b57815dc9409','p1:open','ENTRY','BUY',4,'50.02','2026-03-02T15:00:00+00:00',NULL,NULL);
INSERT INTO "exec_fills" VALUES('OPERATOR:inv-rq-main','TB-a914f2fcbc16079e1377','p1:open','EXIT','SELL',1,'49.98','2026-03-02T15:00:15+00:00',2,'PARTIAL');
INSERT INTO "exec_fills" VALUES('SIM-00003-01','TB-a914f2fcbc16079e1377','p1:open','EXIT','SELL',1,'49.98','2026-03-02T15:00:05+00:00',NULL,NULL);
CREATE TABLE exec_intents (
    order_ref TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    action_id TEXT NOT NULL,
    action TEXT NOT NULL,
    idea_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT,
    quantity INTEGER NOT NULL,
    order_type TEXT,
    limit_price TEXT,
    stop_price TEXT,
    target_price TEXT,
    gate_status TEXT NOT NULL,
    gate_reasons TEXT NOT NULL,
    account TEXT NOT NULL,
    state TEXT NOT NULL,
    broker_status TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    reasons TEXT NOT NULL DEFAULT '[]',
    source_published_at TEXT,
    entry_reference TEXT,
    submitted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL, contract_key TEXT, contract TEXT, plan TEXT,
    UNIQUE (source_id, revision, action_id)
);
INSERT INTO "exec_intents" VALUES('TB-9fa95bd5b57815dc9409','p1',1,'open','OPEN','p1:open','ZZQ','BUY',4,'LMT','50.02',NULL,NULL,'APPROVE','["TEST_APPROVED"]','SIM-PAPER-0001','FILLED','Filled',1,'[]','2026-03-02T15:00:00Z','50.02','2026-03-02T15:00:00+00:00','2026-03-02T15:00:00Z','2026-03-02T15:00:00+00:00','STK:ZZQ:-:-:-:125688064','{"symbol":"ZZQ","asset_class":"EQUITY","sec_type":"STK","exchange":"SMART","currency":"USD","primary_exchange":null,"con_id":125688064,"expiry":null,"strike":null,"right":null,"local_symbol":null,"multiplier":"1","min_tick":"0.01","size_increment":1}',NULL);
INSERT INTO "exec_intents" VALUES('TB-a914f2fcbc16079e1377','c1',1,'x1','REDUCE','p1:open','ZZQ','SELL',2,'LMT','49.49',NULL,NULL,'APPROVE','["TEST_APPROVED"]','SIM-PAPER-0001','FILLED','OperatorSettled',1,'["OPERATOR_SETTLED_FILLED"]','2026-03-02T15:00:00Z',NULL,'2026-03-02T15:00:00+00:00','2026-03-02T15:00:00Z','2026-03-02T15:00:15+00:00','STK:ZZQ:-:-:-:125688064','{"symbol":"ZZQ","asset_class":"EQUITY","sec_type":"STK","exchange":"SMART","currency":"USD","primary_exchange":null,"con_id":125688064,"expiry":null,"strike":null,"right":null,"local_symbol":null,"multiplier":"1","min_tick":"0.01","size_increment":1}',NULL);
CREATE TABLE exec_journal (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    order_ref TEXT,
    idea_id TEXT,
    event TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '{}'
);
INSERT INTO "exec_journal" VALUES(1,'2026-03-02T15:00:00+00:00',NULL,'p1:open','RISK_GATES','{"allocated_equity": null, "baseline": true, "borrowing": null, "dollar_risk": "10.92", "economic_leverage": null, "effective_equity": null, "gates": {"G1": {"codes": ["RISK_BASELINE_CASH_ONLY"], "limit": null, "status": "BASELINE", "value": null}, "G2": {"codes": ["RISK_BASELINE_CASH_ONLY"], "limit": null, "status": "BASELINE", "value": null}, "G3": {"codes": ["RISK_BASELINE_CASH_ONLY"], "limit": null, "status": "BASELINE", "value": null}, "G4": {"codes": ["RISK_BASELINE_CASH_ONLY"], "limit": null, "status": "BASELINE", "value": null}, "G5": {"codes": ["RISK_BASELINE_CASH_ONLY"], "limit": null, "status": "BASELINE", "value": null}, "G6": {"codes": ["RISK_BASELINE_CASH_ONLY"], "limit": null, "status": "BASELINE", "value": null}, "G7": {"codes": ["RISK_BASELINE_CASH_ONLY"], "limit": null, "status": "BASELINE", "value": null}, "G8": {"codes": ["RISK_BASELINE_CASH_ONLY"], "limit": null, "status": "BASELINE", "value": null}, "G9": {"codes": ["RISK_BASELINE_CASH_ONLY"], "limit": null, "status": "BASELINE", "value": null}}, "gross_notional": "200.08", "net_liquidation": null, "performance_margin": null, "portfolio_risk": null, "stage": "EXECUTION"}');
INSERT INTO "exec_journal" VALUES(2,'2026-03-02T15:00:00+00:00','TB-9fa95bd5b57815dc9409','p1:open','INTENT_RECORDED','{"action": "OPEN", "contract": "STK:ZZQ:-:-:-:125688064", "gate": ["TEST_APPROVED"], "limit": "50.02", "orders": ["TB-9fa95bd5b57815dc9409", "TB-9fa95bd5b57815dc9409.STP"], "quantity": 4, "side": "BUY"}');
INSERT INTO "exec_journal" VALUES(3,'2026-03-02T15:00:00+00:00','TB-9fa95bd5b57815dc9409','p1:open','SUBMIT','{"attempt": 1, "children": ["TB-9fa95bd5b57815dc9409.STP"]}');
INSERT INTO "exec_journal" VALUES(4,'2026-03-02T15:00:00+00:00','TB-9fa95bd5b57815dc9409','p1:open','ACK','{"orders": {"TB-9fa95bd5b57815dc9409": "Filled", "TB-9fa95bd5b57815dc9409.STP": "Submitted"}}');
INSERT INTO "exec_journal" VALUES(5,'2026-03-02T15:00:00+00:00','TB-9fa95bd5b57815dc9409','p1:open','FILL','{"exec_id": "SIM-00001-01", "ledger_quantity": 4, "price": "50.02", "quantity": 4, "role": "ENTRY", "side": "BUY"}');
INSERT INTO "exec_journal" VALUES(6,'2026-03-02T15:00:00+00:00','TB-a914f2fcbc16079e1377','p1:open','INTENT_RECORDED','{"action": "REDUCE", "contract": "STK:ZZQ:-:-:-:125688064", "gate": ["TEST_APPROVED"], "limit": "49.49", "orders": ["TB-a914f2fcbc16079e1377"], "quantity": 2, "side": "SELL"}');
INSERT INTO "exec_journal" VALUES(7,'2026-03-02T15:00:00+00:00','TB-9fa95bd5b57815dc9409.STP','p1:open','PROTECTIVE_RESIZED','{"after": 2, "before": 4, "broker_cover": 2, "ledger_cover": 2}');
INSERT INTO "exec_journal" VALUES(8,'2026-03-02T15:00:00+00:00','TB-a914f2fcbc16079e1377','p1:open','SUBMIT','{"attempt": 1, "children": []}');
INSERT INTO "exec_journal" VALUES(9,'2026-03-02T15:00:00+00:00','TB-a914f2fcbc16079e1377','p1:open','ACK_LOST','{"error": "simulated: order placed, acknowledgement lost", "rule": "outcome unknown: look up by order_ref before any resend"}');
INSERT INTO "exec_journal" VALUES(10,'2026-03-02T15:00:00+00:00','TB-a914f2fcbc16079e1377','p1:open','NO_TRACE_LOOKUP','{"seconds_since_submit": 0.0}');
INSERT INTO "exec_journal" VALUES(11,'2026-03-02T15:00:00+00:00','TB-a914f2fcbc16079e1377','p1:open','LOOKUP_NOT_SETTLED','{"needed": 3, "no_trace_lookups": 1, "rule": "exit: resent only after the settle period and enough consecutive no-trace lookups spread over it", "seconds_since_submit": 0.0, "settle_seconds": 10.0}');
INSERT INTO "exec_journal" VALUES(12,'2026-03-02T15:00:05+00:00','TB-a914f2fcbc16079e1377','p1:open','RECOVERY_LOOKUP','{"attempts": 1, "state": "UNRESOLVED"}');
INSERT INTO "exec_journal" VALUES(13,'2026-03-02T15:00:05+00:00','TB-a914f2fcbc16079e1377','p1:open','NO_TRACE_LOOKUP','{"seconds_since_submit": 5.0}');
INSERT INTO "exec_journal" VALUES(14,'2026-03-02T15:00:05+00:00','TB-a914f2fcbc16079e1377','p1:open','LOOKUP_NOT_SETTLED','{"needed": 3, "no_trace_lookups": 2, "rule": "exit: resent only after the settle period and enough consecutive no-trace lookups spread over it", "seconds_since_submit": 5.0, "settle_seconds": 10.0}');
INSERT INTO "exec_journal" VALUES(15,'2026-03-02T15:00:05+00:00',NULL,'p1:open','HELD_WITHOUT_WORKING_STOP','{"held": 4, "may": 2, "rule": "the one alert for held shares without a working stop: a resting exit commits shares but is no stop cover", "without": 2}');
INSERT INTO "exec_journal" VALUES(16,'2026-03-02T15:00:10+00:00','TB-a914f2fcbc16079e1377','p1:open','NO_TRACE_LOOKUP','{"seconds_since_submit": 10.0}');
INSERT INTO "exec_journal" VALUES(17,'2026-03-02T15:00:10+00:00','TB-a914f2fcbc16079e1377','p1:open','RESEND_CANCEL_REQUESTED','{"attempt": 1, "revived": false, "rule": "rule R: the original is asked to be cancelled so that a hidden live order becomes a visible ended one; nothing is ever sent again under this ref"}');
INSERT INTO "exec_journal" VALUES(18,'2026-03-02T15:00:10+00:00','TB-a914f2fcbc16079e1377','p1:open','RESEND_CANCEL_RESULT','{"answer": "failed: invented: the cancel request of the alder desk failed", "attempt": 1, "read_error": null, "result": "UNCONFIRMED", "rule": "the cancel is not confirmed: nothing is sent"}');
INSERT INTO "exec_journal" VALUES(19,'2026-03-02T15:00:10+00:00','TB-a914f2fcbc16079e1377','p1:open','UNKNOWN_OUTCOME_EXIT_NOT_RESENT','{"checked": ["TB-a914f2fcbc16079e1377"], "revived": false, "rule": "rule R: an exit of unknown outcome is never sent again under its ref"}');
INSERT INTO "exec_journal" VALUES(20,'2026-03-02T15:00:10+00:00','TB-9fa95bd5b57815dc9409.STP','p1:open','UNPROTECTED_POSITION','{"detail": "ledger holds 4 (2 not committed to exits); working stop covers 2 (Submitted); BROKER_POSITION_DIFFERS: broker holds 2 in STK:ZZQ:-:-:-:125688064, ledger 4; cover is never sized above what both show (0) and never reduced below 2 (a position read alone never reduces cover; 1 consecutive reads so far); anything held beyond the ledger is left uncovered"}');
INSERT INTO "exec_journal" VALUES(21,'2026-03-02T15:00:10+00:00',NULL,'p1:open','WITHOUT_STOP_TEXT_CHANGED','{"held": 4, "kind": "HELD_WITHOUT_WORKING_STOP", "may": 2, "without": 2}');
INSERT INTO "exec_journal" VALUES(22,'2026-03-02T15:00:15+00:00','TB-a914f2fcbc16079e1377','p1:open','NO_TRACE_LOOKUP','{"seconds_since_submit": 15.0}');
INSERT INTO "exec_journal" VALUES(23,'2026-03-02T15:00:15+00:00','TB-a914f2fcbc16079e1377','p1:open','LOOKUP_NOT_SETTLED','{"needed": 3, "no_trace_lookups": 1, "rule": "exit: resent only after the settle period and enough consecutive no-trace lookups spread over it", "seconds_since_submit": 15.0, "settle_seconds": 10.0}');
INSERT INTO "exec_journal" VALUES(24,'2026-03-02T15:00:15+00:00','TB-a914f2fcbc16079e1377','p1:open','OPERATOR_SETTLEMENT','{"action": "SETTLE", "before": {"intent": {"attempts": 1, "filled": 0, "reasons": [], "state": "UNRESOLVED"}, "open_exceptions": ["HELD_WITHOUT_WORKING_STOP", "UNKNOWN_OUTCOME_EXIT_NOT_RESENT", "UNPROTECTED_POSITION"], "position": {"avg_price": "50.0200", "protection": "UNPROTECTED", "quantity": 4, "status": "OPEN"}}, "declared_filled": 2, "declared_price": "49.98", "declared_quantity": 2, "exceptions_ended": ["UNKNOWN_OUTCOME_EXIT_NOT_RESENT"], "fill_applied": 2, "intent_state": "FILLED", "note": "invented: checked every client at the alder desk", "note_sha256": "fa0818c58f4dcb7c339e9c9f9b73ed9ca5875b10ca0694e196bbb79bf37e79ac", "operator": "inv-op-alder", "outcome": "FILLED", "request_id": "inv-rq-main", "rule": "operator declaration after checking the broker; ledger moved as by a fill", "status": "APPLIED", "target": "TB-a914f2fcbc16079e1377"}');
INSERT INTO "exec_journal" VALUES(25,'2026-03-02T15:00:20+00:00','TB-9fa95bd5b57815dc9409.STP','p1:open','PROTECTION_RESTORED','{}');
INSERT INTO "exec_journal" VALUES(26,'2026-03-02T15:00:20+00:00','TB-a914f2fcbc16079e1377','p1:open','OPERATOR_SETTLEMENT_VERIFIED','{"contract": "STK:ZZQ:-:-:-:125688064", "exception_id": 4, "reconciliation_at": "2026-03-02T15:00:20+00:00", "rule": "full sync and reconciliation after the settlement: contract clean"}');
INSERT INTO "exec_journal" VALUES(27,'2026-03-02T15:00:30+00:00','TB-a914f2fcbc16079e1377','p1:open','FILL','{"exec_id": "SIM-00003-01", "ledger_quantity": 1, "price": "49.98", "quantity": 1, "role": "EXIT", "side": "SELL"}');
INSERT INTO "exec_journal" VALUES(28,'2026-03-02T15:00:30+00:00','TB-a914f2fcbc16079e1377','p1:open','DECLARED_FILL_PARTIAL','{"declared": 2, "evidenced": 1, "exec_ids": ["SIM-00003-01"], "rule": "evidenced part replaces the declaration; the rest stays counted", "still_counted": 1}');
INSERT INTO "exec_journal" VALUES(29,'2026-03-02T15:00:30+00:00','TB-9fa95bd5b57815dc9409.STP','p1:open','PROTECTIVE_CANCELLED','{"reason": "follower position is flat"}');
CREATE TABLE exec_orders (
    order_ref TEXT PRIMARY KEY,
    intent_ref TEXT NOT NULL REFERENCES exec_intents(order_ref),
    idea_id TEXT NOT NULL,
    role TEXT NOT NULL,
    parent_ref TEXT,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    order_type TEXT NOT NULL,
    limit_price TEXT,
    stop_price TEXT,
    status TEXT NOT NULL,
    filled_quantity INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
, contract_key TEXT, condition TEXT);
INSERT INTO "exec_orders" VALUES('TB-9fa95bd5b57815dc9409','TB-9fa95bd5b57815dc9409','p1:open','ENTRY',NULL,'ZZQ','BUY',4,'LMT','50.02',NULL,'Filled',4,'2026-03-02T15:00:00+00:00','STK:ZZQ:-:-:-:125688064',NULL);
INSERT INTO "exec_orders" VALUES('TB-9fa95bd5b57815dc9409.STP','TB-9fa95bd5b57815dc9409','p1:open','STOP','TB-9fa95bd5b57815dc9409','ZZQ','SELL',2,'STP',NULL,'47.29','Cancelled',0,'2026-03-02T15:00:30+00:00','STK:ZZQ:-:-:-:125688064',NULL);
INSERT INTO "exec_orders" VALUES('TB-a914f2fcbc16079e1377','TB-a914f2fcbc16079e1377','p1:open','EXIT',NULL,'ZZQ','SELL',2,'LMT','49.49',NULL,'Filled',2,'2026-03-02T15:00:30+00:00','STK:ZZQ:-:-:-:125688064',NULL);
CREATE TABLE exec_positions (
    idea_id TEXT PRIMARY KEY,
    symbol TEXT NOT NULL,
    asset_class TEXT NOT NULL,
    position_side TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity >= 0),
    avg_price TEXT,
    stop_price TEXT,
    target_price TEXT,
    stop_ref TEXT,
    target_ref TEXT,
    status TEXT NOT NULL,
    protection TEXT,
    updated_at TEXT NOT NULL
, contract_key TEXT, contract TEXT, protection_series TEXT, reference_key TEXT, backstop_ref TEXT, backstop_price TEXT, publisher_stop TEXT, mapping_terms TEXT);
INSERT INTO "exec_positions" VALUES('p1:open','ZZQ','EQUITY','LONG',0,'50.0200','47.29',NULL,'TB-9fa95bd5b57815dc9409.STP',NULL,'CLOSED','UNKNOWN','2026-03-02T15:00:30+00:00','STK:ZZQ:-:-:-:125688064','{"symbol":"ZZQ","asset_class":"EQUITY","sec_type":"STK","exchange":"SMART","currency":"USD","primary_exchange":null,"con_id":125688064,"expiry":null,"strike":null,"right":null,"local_symbol":null,"multiplier":"1","min_tick":"0.01","size_increment":1}',NULL,NULL,NULL,NULL,NULL,NULL);
DELETE FROM "sqlite_sequence";
INSERT INTO "sqlite_sequence" VALUES('exec_journal',29);
INSERT INTO "sqlite_sequence" VALUES('exec_exceptions',5);
COMMIT;
