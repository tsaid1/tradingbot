BEGIN TRANSACTION;
CREATE TABLE sim_contract_positions (
    contract_key TEXT PRIMARY KEY,
    symbol TEXT NOT NULL,
    contract_json TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    avg_cost TEXT
);
INSERT INTO "sim_contract_positions" VALUES('STK:ZZQ:-:-:-:125688064','ZZQ','{"symbol":"ZZQ","asset_class":"EQUITY","sec_type":"STK","exchange":"SMART","currency":"USD","primary_exchange":null,"con_id":125688064,"expiry":null,"strike":null,"right":null,"local_symbol":null,"multiplier":"1","min_tick":"0.01","size_increment":1}',1,'50.0200');
CREATE TABLE sim_contracts (
    contract_key TEXT PRIMARY KEY,
    symbol TEXT NOT NULL,
    asset_class TEXT NOT NULL,
    month TEXT,
    contract_json TEXT NOT NULL
);
CREATE TABLE sim_executions (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    exec_id TEXT NOT NULL UNIQUE,
    broker_order_id INTEGER NOT NULL,
    order_ref TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    price TEXT NOT NULL,
    executed_at TEXT NOT NULL
);
INSERT INTO "sim_executions" VALUES(1,'SIM-00001-01',1,'TB-9fa95bd5b57815dc9409','ZZQ','BUY',4,'50.02','2026-03-02T15:00:00+00:00');
INSERT INTO "sim_executions" VALUES(2,'SIM-00003-01',3,'TB-a914f2fcbc16079e1377','ZZQ','SELL',1,'49.98','2026-03-02T15:00:05+00:00');
INSERT INTO "sim_executions" VALUES(3,'SIM-00003-02',3,'TB-a914f2fcbc16079e1377','ZZQ','SELL',1,'49.98','2026-03-02T15:00:05+00:00');
INSERT INTO "sim_executions" VALUES(4,'SIM-00003-03',3,'TB-a914f2fcbc16079e1377','ZZQ','SELL',1,'49.98','2026-03-02T15:00:05+00:00');
CREATE TABLE sim_orders (
    broker_order_id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_ref TEXT NOT NULL,
    parent_ref TEXT,
    symbol TEXT NOT NULL,
    asset_class TEXT NOT NULL,
    con_id INTEGER,
    side TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    order_type TEXT NOT NULL,
    limit_price TEXT,
    stop_price TEXT,
    tif TEXT NOT NULL,
    reduce_only INTEGER NOT NULL,
    status TEXT NOT NULL,
    filled_quantity INTEGER NOT NULL DEFAULT 0,
    avg_fill_price TEXT,
    reason TEXT NOT NULL DEFAULT '',
    held INTEGER NOT NULL DEFAULT 0,
    placed_at TEXT,
    pending_action TEXT,
    pending_quantity INTEGER,
    pending_limit TEXT,
    pending_stop TEXT,
    pending_at TEXT,
    pending_race TEXT,
    activated INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
, contract_json TEXT, condition_json TEXT, condition_released INTEGER NOT NULL DEFAULT 0, pending_trigger TEXT);
INSERT INTO "sim_orders" VALUES(1,'TB-9fa95bd5b57815dc9409',NULL,'ZZQ','EQUITY',125688064,'BUY',4,'LMT','50.02',NULL,'DAY',0,'Filled',4,'50.0200','',0,'2026-03-02T15:00:00+00:00',NULL,NULL,NULL,NULL,NULL,NULL,0,'2026-03-02T15:00:00+00:00','{"symbol":"ZZQ","asset_class":"EQUITY","sec_type":"STK","exchange":"SMART","currency":"USD","primary_exchange":null,"con_id":125688064,"expiry":null,"strike":null,"right":null,"local_symbol":null,"multiplier":"1","min_tick":"0.01","size_increment":1}',NULL,0,NULL);
INSERT INTO "sim_orders" VALUES(2,'TB-9fa95bd5b57815dc9409.STP','TB-9fa95bd5b57815dc9409','ZZQ','EQUITY',125688064,'SELL',1,'STP',NULL,'47.29','GTC',1,'Cancelled',0,NULL,'CANCELLED_BY_CLIENT',0,'2026-03-02T15:00:00+00:00',NULL,NULL,NULL,NULL,NULL,NULL,1,'2026-03-02T15:00:20+00:00','{"symbol":"ZZQ","asset_class":"EQUITY","sec_type":"STK","exchange":"SMART","currency":"USD","primary_exchange":null,"con_id":125688064,"expiry":null,"strike":null,"right":null,"local_symbol":null,"multiplier":"1","min_tick":"0.01","size_increment":1}',NULL,0,NULL);
INSERT INTO "sim_orders" VALUES(3,'TB-a914f2fcbc16079e1377',NULL,'ZZQ','EQUITY',125688064,'SELL',3,'LMT','49.49',NULL,'DAY',1,'Filled',3,'49.9800','',1,'2026-03-02T15:00:00+00:00',NULL,NULL,NULL,NULL,NULL,NULL,0,'2026-03-02T15:00:05+00:00','{"symbol":"ZZQ","asset_class":"EQUITY","sec_type":"STK","exchange":"SMART","currency":"USD","primary_exchange":null,"con_id":125688064,"expiry":null,"strike":null,"right":null,"local_symbol":null,"multiplier":"1","min_tick":"0.01","size_increment":1}',NULL,0,NULL);
CREATE TABLE sim_positions (
    symbol TEXT PRIMARY KEY,
    asset_class TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    avg_cost TEXT
);
CREATE TABLE sim_quotes (
    symbol TEXT PRIMARY KEY,
    bid TEXT, ask TEXT, last TEXT,
    received_at TEXT NOT NULL,
    quality TEXT NOT NULL,
    updated_at TEXT,
    bid_at TEXT,
    ask_at TEXT
);
INSERT INTO "sim_quotes" VALUES('ZZQ','49.98','50.02',NULL,'2026-03-02T15:00:20+00:00','LIVE','2026-03-02T15:00:20+00:00','2026-03-02T15:00:20+00:00','2026-03-02T15:00:20+00:00');
CREATE INDEX sim_orders_ref ON sim_orders(order_ref);
DELETE FROM "sqlite_sequence";
INSERT INTO "sqlite_sequence" VALUES('sim_orders',3);
INSERT INTO "sqlite_sequence" VALUES('sim_executions',4);
COMMIT;
