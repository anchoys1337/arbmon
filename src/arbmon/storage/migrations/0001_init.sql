CREATE TABLE network_states (
    exchange      TEXT NOT NULL,
    currency_id   TEXT NOT NULL,
    network_code  TEXT NOT NULL,
    state_json    TEXT NOT NULL,
    pending_json  TEXT,
    pending_polls INTEGER NOT NULL DEFAULT 0,
    updated_at    REAL NOT NULL,
    PRIMARY KEY (exchange, currency_id, network_code)
);

CREATE TABLE status_events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    kind            TEXT NOT NULL,
    exchange        TEXT NOT NULL,
    currency_id     TEXT,
    network_code    TEXT,
    old             TEXT,
    new             TEXT,
    at              REAL NOT NULL,
    flaps_24h       INTEGER NOT NULL DEFAULT 0,
    during_downtime INTEGER NOT NULL DEFAULT 0,
    detail          TEXT NOT NULL DEFAULT ''
);
CREATE INDEX ix_status_events_key_at ON status_events (exchange, currency_id, network_code, at);

CREATE TABLE exchange_flags (
    exchange     TEXT PRIMARY KEY,
    unstable     INTEGER NOT NULL DEFAULT 0,
    stable_polls INTEGER NOT NULL DEFAULT 0,
    updated_at   REAL NOT NULL
);

CREATE TABLE listings_seen (
    exchange      TEXT NOT NULL,
    symbol        TEXT NOT NULL,
    first_seen_at REAL NOT NULL,
    PRIMARY KEY (exchange, symbol)
);

CREATE TABLE route_states (
    route_key             TEXT PRIMARY KEY,
    group_key             TEXT NOT NULL,
    state                 TEXT NOT NULL,
    first_seen_at         REAL NOT NULL,
    last_seen_at          REAL NOT NULL,
    chronic_since         REAL NOT NULL,
    cooldown_until        REAL NOT NULL DEFAULT 0,
    last_alert_net_pct    TEXT,
    last_alert_confidence TEXT,
    watch_since           REAL,
    watch_notified_at     REAL
);

CREATE TABLE alerts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    group_key  TEXT NOT NULL,
    chat       TEXT NOT NULL,
    message_id INTEGER,
    sent_at    REAL NOT NULL,
    confidence TEXT NOT NULL,
    feedback   INTEGER
);

CREATE TABLE alert_routes (
    alert_id             INTEGER NOT NULL REFERENCES alerts(id),
    route_key            TEXT NOT NULL,
    rank                 INTEGER NOT NULL,
    buy_key              TEXT NOT NULL,
    sell_key             TEXT NOT NULL,
    sell_exchange        TEXT NOT NULL,
    sell_symbol          TEXT NOT NULL,
    cost_usd             TEXT NOT NULL,
    tokens_received      TEXT NOT NULL,
    sell_unit            INTEGER NOT NULL,
    sell_taker           TEXT NOT NULL,
    net_pct              TEXT NOT NULL,
    eta_s                REAL NOT NULL,
    confidence           TEXT NOT NULL,
    outcome_eta_net_pct  TEXT,
    outcome_2eta_net_pct TEXT,
    outcome_label        TEXT,
    PRIMARY KEY (alert_id, route_key)
);

CREATE TABLE mutes (
    key   TEXT PRIMARY KEY,
    until REAL NOT NULL
);
