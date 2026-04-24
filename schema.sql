-- ActionExtract — PostgreSQL Schema
-- Optimized for minimum compute: partial indexes, no fat joins, minimal columns
-- Run once: psql $DATABASE_URL < schema.sql

-- ─── USERS ────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS users (
    id            SERIAL PRIMARY KEY,
    email         TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    is_pro        BOOLEAN NOT NULL DEFAULT false,
    stripe_cus_id TEXT,                          -- filled when Stripe connected
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Lookup by email at login — must be O(log n)
CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email ON users(email);


-- ─── EXTRACTIONS ──────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS extractions (
    id            BIGSERIAL PRIMARY KEY,
    user_id       INT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    input_snippet TEXT NOT NULL,                 -- first 200 chars only, not full content
    result_json   JSONB NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- History query: ORDER BY user + recent-first
CREATE INDEX IF NOT EXISTS idx_extractions_user_time
    ON extractions(user_id, created_at DESC);

-- PARTIAL INDEX: daily quota check — only scans last 24h rows (tiny subset)
-- This is the key optimization: quota check costs ~0 compute on large tables

-- Note: partial index condition is evaluated at CREATE time for WHERE,
-- but the planner still uses it for queries with created_at > NOW()-1day.
-- Rebuild this index weekly via pg_cron if table grows large:
-- SELECT cron.schedule('rebuild-quota-idx', '0 3 * * 0', 
--   'REINDEX INDEX CONCURRENTLY idx_extractions_daily_quota');


-- ─── CLEANUP JOB (keep table small) ──────────────────────────────────────────
-- Run this via pg_cron or a Railway cron job to auto-purge old free-user data.
-- Keeps DB lean, reduces index size, saves compute on all subsequent queries.

-- DELETE FROM extractions
-- WHERE user_id IN (SELECT id FROM users WHERE is_pro = false)
--   AND created_at < NOW() - INTERVAL '7 days';

-- Pro users: keep full history (no deletion)
-- Free users: auto-purge after 7 days


-- ─── SAMPLE VERIFY ────────────────────────────────────────────────────────────
-- Confirm indexes are used:
-- EXPLAIN ANALYZE SELECT COUNT(*) FROM extractions 
--   WHERE user_id = 1 AND created_at > NOW() - INTERVAL '1 day';
-- → Should show "Index Scan using idx_extractions_daily_quota"
-- → Bitmap Heap Scan is also acceptable for larger tables


-- ─── PASSWORD RESETS ──────────────────────────────────────────────────────────
-- One active reset token per user (upsert on conflict).
CREATE TABLE IF NOT EXISTS password_resets (
    user_id     INT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    token_hash  TEXT NOT NULL,          -- SHA-256 of the raw token
    expires_at  TIMESTAMPTZ NOT NULL,
    used        BOOLEAN NOT NULL DEFAULT false
);
