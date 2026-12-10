-- Riftbound tracker schema, phase 1.
-- Runs automatically the first time the Postgres container starts with an empty data dir.
-- Safe to re-run: every statement is idempotent.

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'timescaledb') THEN
        CREATE EXTENSION IF NOT EXISTS timescaledb;
    END IF;
END $$;

-- Cards, legends, battlefields, runes, and (later) deck archetypes.
CREATE TABLE IF NOT EXISTS entity (
    id                    BIGSERIAL PRIMARY KEY,
    type                  TEXT NOT NULL,              -- 'card', 'legend', 'battlefield', 'rune', 'deck', ...
    name                  TEXT NOT NULL,
    riftcodex_id          TEXT UNIQUE,
    riftbound_id          TEXT,
    set_id                TEXT,
    rarity                TEXT,
    domains               TEXT[],
    tcgplayer_product_id  BIGINT,
    alternate_art         BOOLEAN NOT NULL DEFAULT FALSE,
    data                  JSONB,
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS entity_tcgplayer_idx ON entity (tcgplayer_product_id);
CREATE INDEX IF NOT EXISTS entity_name_idx ON entity (lower(name));

-- Strings that refer to an entity. One alias can point at several entities
-- (e.g. a champion name shared by a legend and a unit); the LLM tagger resolves that later.
CREATE TABLE IF NOT EXISTS entity_alias (
    alias      TEXT NOT NULL,          -- stored lower-case
    entity_id  BIGINT NOT NULL REFERENCES entity(id) ON DELETE CASCADE,
    source     TEXT NOT NULL DEFAULT 'catalog',   -- 'catalog' or 'manual'
    PRIMARY KEY (alias, entity_id)
);

-- Every TCGplayer product in the Riftbound category (singles and sealed).
CREATE TABLE IF NOT EXISTS tcg_product (
    product_id   BIGINT PRIMARY KEY,
    group_id     BIGINT NOT NULL,
    group_name   TEXT,
    name         TEXT NOT NULL,
    clean_name   TEXT,
    url          TEXT,
    entity_id    BIGINT REFERENCES entity(id) ON DELETE SET NULL,
    extended     JSONB,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- One row per product, printing and source per day.
CREATE TABLE IF NOT EXISTS price_snapshot (
    ts          DATE NOT NULL,
    product_id  BIGINT NOT NULL,
    source      TEXT NOT NULL,                 -- 'tcgplayer', later 'cardmarket', 'ebay'
    sub_type    TEXT NOT NULL DEFAULT '',      -- 'Normal', 'Foil', ...
    market      NUMERIC(12,2),
    low         NUMERIC(12,2),
    mid         NUMERIC(12,2),
    high        NUMERIC(12,2),
    direct_low  NUMERIC(12,2),
    PRIMARY KEY (ts, product_id, source, sub_type)
);
CREATE INDEX IF NOT EXISTS price_snapshot_product_idx ON price_snapshot (product_id, ts DESC);

-- Social authors, so reach weights can use follower counts.
CREATE TABLE IF NOT EXISTS author (
    source      TEXT NOT NULL,
    author_id   TEXT NOT NULL,
    handle      TEXT,
    display     TEXT,
    followers   BIGINT,
    boost       REAL NOT NULL DEFAULT 1.0,     -- manual weight for known high-signal authors
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (source, author_id)
);

-- Raw collected posts, videos and comments. Kept forever so they can be re-scored.
CREATE TABLE IF NOT EXISTS post (
    id            BIGSERIAL PRIMARY KEY,
    source        TEXT NOT NULL,               -- 'bluesky', 'youtube_video', 'youtube_comment', ...
    external_id   TEXT NOT NULL,
    parent_id     TEXT,                        -- e.g. the video a comment belongs to
    url           TEXT,
    author_id     TEXT,
    title         TEXT,
    text          TEXT NOT NULL,
    lang          TEXT,
    created_at    TIMESTAMPTZ NOT NULL,
    likes         BIGINT,
    reposts       BIGINT,
    replies       BIGINT,
    views         BIGINT,
    matched_query TEXT,
    raw           JSONB,
    collected_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    tagged_at     TIMESTAMPTZ,                 -- set by the phase 2 LLM tagger
    UNIQUE (source, external_id)
);
CREATE INDEX IF NOT EXISTS post_created_idx ON post (created_at DESC);
CREATE INDEX IF NOT EXISTS post_untagged_idx ON post (id) WHERE tagged_at IS NULL;

-- Entities named in a post. Phase 1 writes alias candidates (method='alias');
-- phase 2 adds LLM-confirmed rows with stance and score.
CREATE TABLE IF NOT EXISTS mention (
    post_id        BIGINT NOT NULL REFERENCES post(id) ON DELETE CASCADE,
    entity_id      BIGINT NOT NULL REFERENCES entity(id) ON DELETE CASCADE,
    method         TEXT NOT NULL,              -- 'alias' or 'llm'
    model_version  TEXT NOT NULL DEFAULT '',
    stance         TEXT,                       -- 'bullish', 'bearish', 'neutral'
    score          REAL,                       -- -1..+1
    reason         TEXT,
    weight         REAL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (post_id, entity_id, method, model_version)
);
CREATE INDEX IF NOT EXISTS mention_entity_idx ON mention (entity_id);

-- Tournament top-cut decks (filled from phase 1b once a decklist source is wired up).
CREATE TABLE IF NOT EXISTS deck_result (
    id          BIGSERIAL PRIMARY KEY,
    source      TEXT NOT NULL,
    external_id TEXT NOT NULL,
    event       TEXT,
    event_date  DATE,
    placement   INTEGER,
    legend      TEXT,
    archetype   TEXT,
    cards       JSONB,
    url         TEXT,
    collected_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (source, external_id)
);

-- Daily per-entity features, rebuilt nightly in phase 2.
CREATE TABLE IF NOT EXISTS signal_daily (
    date                DATE NOT NULL,
    entity_id           BIGINT NOT NULL REFERENCES entity(id) ON DELETE CASCADE,
    mention_count       INTEGER,
    weighted_sentiment  REAL,
    buzz_zscore         REAL,
    deck_share          REAL,
    price_change_1d     REAL,
    price_change_7d     REAL,
    alert_score         REAL,
    PRIMARY KEY (date, entity_id)
);

-- Cursors and "last seen" markers for each collector.
CREATE TABLE IF NOT EXISTS collector_state (
    key         TEXT PRIMARY KEY,
    value       JSONB NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- One row per collector run, for health checks and the "collector down" alert.
CREATE TABLE IF NOT EXISTS collector_run (
    id           BIGSERIAL PRIMARY KEY,
    collector    TEXT NOT NULL,
    started_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at  TIMESTAMPTZ,
    status       TEXT NOT NULL DEFAULT 'running',   -- 'running', 'ok', 'error'
    items        INTEGER NOT NULL DEFAULT 0,
    error        TEXT
);
CREATE INDEX IF NOT EXISTS collector_run_idx ON collector_run (collector, started_at DESC);

-- Turn the time-heavy tables into hypertables when TimescaleDB is present.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'timescaledb') THEN
        PERFORM create_hypertable('price_snapshot', 'ts',
            chunk_time_interval => INTERVAL '90 days', if_not_exists => TRUE, migrate_data => TRUE);
        PERFORM create_hypertable('signal_daily', 'date',
            chunk_time_interval => INTERVAL '90 days', if_not_exists => TRUE, migrate_data => TRUE);
    END IF;
END $$;

-- Added for the TopDeck.gg decklist collector. Player names are not stored.
ALTER TABLE deck_result ADD COLUMN IF NOT EXISTS tournament_id TEXT;
ALTER TABLE deck_result ADD COLUMN IF NOT EXISTS format TEXT;
ALTER TABLE deck_result ADD COLUMN IF NOT EXISTS players_count INTEGER;
ALTER TABLE deck_result ADD COLUMN IF NOT EXISTS wins INTEGER;
ALTER TABLE deck_result ADD COLUMN IF NOT EXISTS losses INTEGER;
ALTER TABLE deck_result ADD COLUMN IF NOT EXISTS draws INTEGER;
ALTER TABLE deck_result ADD COLUMN IF NOT EXISTS decklist_raw TEXT;
CREATE INDEX IF NOT EXISTS deck_result_date_idx ON deck_result (event_date DESC);

-- Phase 2: signals, alerts, LLM usage, and human labels.
ALTER TABLE signal_daily ADD COLUMN IF NOT EXISTS weighted_mentions REAL;
ALTER TABLE signal_daily ADD COLUMN IF NOT EXISTS deck_count_7d INTEGER;
ALTER TABLE signal_daily ADD COLUMN IF NOT EXISTS deck_count_prev_7d INTEGER;
ALTER TABLE signal_daily ADD COLUMN IF NOT EXISTS market_price NUMERIC(12,2);
ALTER TABLE signal_daily ADD COLUMN IF NOT EXISTS price_change_3d REAL;
ALTER TABLE signal_daily ADD COLUMN IF NOT EXISTS price_low_30d NUMERIC(12,2);
ALTER TABLE signal_daily ADD COLUMN IF NOT EXISTS price_high_30d NUMERIC(12,2);
ALTER TABLE signal_daily ADD COLUMN IF NOT EXISTS sentiment_7d REAL;
ALTER TABLE signal_daily ADD COLUMN IF NOT EXISTS mentions_7d INTEGER;

-- Token usage per tagging call, so real cost can be measured.
CREATE TABLE IF NOT EXISTS llm_usage (
    id             BIGSERIAL PRIMARY KEY,
    at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    purpose        TEXT NOT NULL,          -- 'tagging', 'alert_note'
    model          TEXT NOT NULL,
    posts          INTEGER NOT NULL DEFAULT 0,
    input_tokens   INTEGER NOT NULL DEFAULT 0,
    output_tokens  INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS llm_usage_at_idx ON llm_usage (at DESC);

-- Alerts that were sent, so the same alert isn't repeated every run.
CREATE TABLE IF NOT EXISTS alert_log (
    id         BIGSERIAL PRIMARY KEY,
    rule       TEXT NOT NULL,
    entity_id  BIGINT REFERENCES entity(id) ON DELETE CASCADE,
    date       DATE NOT NULL,
    message    TEXT NOT NULL,
    note       TEXT,
    sent       BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS alert_log_rule_idx ON alert_log (rule, entity_id, date DESC);

-- Your own labels from the dashboard review queue, used to measure tagging accuracy.
CREATE TABLE IF NOT EXISTS human_label (
    post_id     BIGINT NOT NULL REFERENCES post(id) ON DELETE CASCADE,
    entity_id   BIGINT NOT NULL REFERENCES entity(id) ON DELETE CASCADE,
    relevant    BOOLEAN NOT NULL,
    stance      TEXT,
    labeled_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (post_id, entity_id)
);

-- Language detection and English translation, filled by the tagger.
ALTER TABLE post ADD COLUMN IF NOT EXISTS lang_detected TEXT;   -- ISO 639-1, e.g. 'en', 'fr', 'ja'
ALTER TABLE post ADD COLUMN IF NOT EXISTS text_en TEXT;         -- English translation; NULL when already English
