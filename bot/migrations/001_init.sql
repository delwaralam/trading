-- Version 1 schema. Money is integer cents. Times are UTC ISO-8601 text.

CREATE TABLE sessions (
    id          INTEGER PRIMARY KEY,
    day         TEXT NOT NULL UNIQUE,                       -- YYYY-MM-DD, New York trading day
    mode        TEXT NOT NULL CHECK (mode IN ('paper', 'live')),
    started_at  TEXT,
    ended_at    TEXT,
    status      TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed', 'skipped'))
);

CREATE TABLE candidates (
    id                INTEGER PRIMARY KEY,
    session_id        INTEGER NOT NULL REFERENCES sessions(id),
    ticker            TEXT NOT NULL,
    state             TEXT NOT NULL,
    range_high_cents  INTEGER,
    range_low_cents   INTEGER,
    skip_reason       TEXT,
    UNIQUE (session_id, ticker)
);

CREATE TABLE signals (
    id            INTEGER PRIMARY KEY,
    candidate_id  INTEGER NOT NULL REFERENCES candidates(id),
    time_utc      TEXT NOT NULL,
    price_cents   INTEGER NOT NULL,
    volume_ratio  REAL,
    result        TEXT NOT NULL
);

CREATE TABLE risk_checks (
    id          INTEGER PRIMARY KEY,
    signal_id   INTEGER NOT NULL REFERENCES signals(id),
    rule        TEXT NOT NULL,
    result      TEXT NOT NULL CHECK (result IN ('PASS', 'BLOCK')),
    reason      TEXT,
    time_utc    TEXT NOT NULL
);

CREATE TABLE orders (
    id            TEXT PRIMARY KEY,                         -- broker order id
    candidate_id  INTEGER NOT NULL REFERENCES candidates(id),
    side          TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
    qty           INTEGER NOT NULL CHECK (qty > 0),
    limit_cents   INTEGER,
    stop_cents    INTEGER,
    target_cents  INTEGER,
    status        TEXT NOT NULL,
    submitted_at  TEXT NOT NULL
);

CREATE TABLE fills (
    id           INTEGER PRIMARY KEY,
    order_id     TEXT NOT NULL REFERENCES orders(id),
    time_utc     TEXT NOT NULL,
    price_cents  INTEGER NOT NULL,
    qty          INTEGER NOT NULL CHECK (qty > 0)
);

CREATE TABLE trades (
    id           INTEGER PRIMARY KEY,
    candidate_id INTEGER NOT NULL REFERENCES candidates(id),
    entry_cents  INTEGER NOT NULL,
    exit_cents   INTEGER,
    qty          INTEGER NOT NULL CHECK (qty > 0),
    pnl_cents    INTEGER,
    r_multiple   REAL,
    exit_reason  TEXT,
    closed_at    TEXT
);

CREATE TABLE halts (
    id          INTEGER PRIMARY KEY,
    session_id  INTEGER NOT NULL REFERENCES sessions(id),
    reason      TEXT NOT NULL,
    set_at      TEXT NOT NULL,
    cleared_at  TEXT,
    cleared_by  TEXT
);

CREATE TABLE events (
    id          INTEGER PRIMARY KEY,
    session_id  INTEGER REFERENCES sessions(id),
    time_utc    TEXT NOT NULL,
    event       TEXT NOT NULL,
    payload     TEXT
);

CREATE TABLE settings_history (
    id         INTEGER PRIMARY KEY,
    time_utc   TEXT NOT NULL,
    key        TEXT NOT NULL,
    old_value  TEXT,
    new_value  TEXT,
    source     TEXT NOT NULL
);

CREATE INDEX idx_candidates_session ON candidates (session_id);
CREATE INDEX idx_signals_candidate  ON signals (candidate_id);
CREATE INDEX idx_risk_signal        ON risk_checks (signal_id);
CREATE INDEX idx_orders_candidate   ON orders (candidate_id);
CREATE INDEX idx_fills_order        ON fills (order_id);
CREATE INDEX idx_trades_closed      ON trades (closed_at);
CREATE INDEX idx_halts_session      ON halts (session_id);
CREATE INDEX idx_events_session     ON events (session_id);
CREATE INDEX idx_events_time        ON events (time_utc);
