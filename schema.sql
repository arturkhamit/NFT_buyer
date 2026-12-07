-- Idempotent: safe on an empty database and on the legacy users table, any number of times.
-- Must be run by the owner of users (ALTER TABLE); otherwise PostgreSQL's error is left to surface.

CREATE TABLE IF NOT EXISTS users (
    user_id BIGINT PRIMARY KEY,
    stars   INTEGER NOT NULL DEFAULT 0
);

DO $$
BEGIN
    -- Never silently alter money: refuse to touch a table with negative balances.
    IF EXISTS (SELECT 1 FROM users WHERE stars < 0) THEN
        RAISE EXCEPTION 'users.stars has negative values; fix them manually before migrating';
    END IF;
    -- A legacy column we do not know that is NOT NULL without a default would make every new user insert fail.
    IF EXISTS (
        SELECT 1 FROM pg_attribute
        WHERE attrelid = 'users'::regclass AND attnum > 0 AND NOT attisdropped AND attnotnull
          AND NOT atthasdef AND attidentity = '' AND attgenerated = '' AND attname NOT IN ('user_id', 'stars')
    ) THEN
        RAISE EXCEPTION 'users has an extra NOT NULL column without a default; fix it manually before migrating';
    END IF;
    IF (SELECT atttypid FROM pg_attribute WHERE attrelid = 'users'::regclass AND attname = 'user_id')
       <> 'int8'::regtype THEN
        ALTER TABLE users ALTER COLUMN user_id TYPE BIGINT;
    END IF;
    -- ON CONFLICT (user_id) needs a unique index on user_id alone.
    IF NOT EXISTS (
        SELECT 1 FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attname = 'user_id'
        WHERE i.indrelid = 'users'::regclass AND i.indisunique AND i.indnatts = 1
          AND i.indpred IS NULL AND i.indkey[0] = a.attnum
    ) THEN
        CREATE UNIQUE INDEX users_user_id_key ON users (user_id);
    END IF;
END $$;

UPDATE users SET stars = 0 WHERE stars IS NULL;
ALTER TABLE users ALTER COLUMN stars SET DEFAULT 0;
ALTER TABLE users ALTER COLUMN stars SET NOT NULL;
ALTER TABLE users ADD COLUMN IF NOT EXISTS auto_since TIMESTAMPTZ;
ALTER TABLE users ADD COLUMN IF NOT EXISTS max_price  INTEGER;
ALTER TABLE users ADD COLUMN IF NOT EXISTS max_supply INTEGER;
ALTER TABLE users ADD COLUMN IF NOT EXISTS copies     INTEGER;
-- Stars Telegram refunded after they were spent; later credits repay it first.
ALTER TABLE users ADD COLUMN IF NOT EXISTS debt       INTEGER NOT NULL DEFAULT 0 CHECK (debt >= 0);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'users'::regclass AND conname = 'users_stars_nonneg') THEN
        ALTER TABLE users ADD CONSTRAINT users_stars_nonneg CHECK (stars >= 0);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'users'::regclass AND conname = 'users_auto_valid') THEN
        ALTER TABLE users ADD CONSTRAINT users_auto_valid
            CHECK (max_price >= 0 AND max_supply >= 0 AND copies >= 0);
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS payments (
    charge_id  TEXT PRIMARY KEY,
    user_id    BIGINT NOT NULL,
    amount     INTEGER NOT NULL CHECK (amount > 0),
    status     TEXT NOT NULL DEFAULT 'credited' CHECK (status IN ('credited', 'refunding', 'refunded')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS purchases (
    id         BIGSERIAL PRIMARY KEY,
    user_id    BIGINT NOT NULL,
    gift_id    BIGINT NOT NULL,
    route      TEXT NOT NULL CHECK (route IN ('bot', 'owner')),
    price      INTEGER NOT NULL CHECK (price > 0),
    debit      INTEGER NOT NULL CHECK (debit >= 0 AND debit <= price),
    status     TEXT NOT NULL DEFAULT 'reserved'
               CHECK (status IN ('reserved', 'sent', 'failed', 'released', 'unknown')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS purchases_gift_user_idx ON purchases (gift_id, user_id);
CREATE INDEX IF NOT EXISTS purchases_status_idx ON purchases (status);

CREATE TABLE IF NOT EXISTS seen_gifts (
    gift_id BIGINT PRIMARY KEY,
    state   TEXT NOT NULL CHECK (state IN ('open', 'done'))
);
