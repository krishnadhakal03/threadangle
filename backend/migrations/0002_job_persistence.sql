-- 0002_job_persistence.sql — ThreadAngle job persistence (Phase 1, Gate 4).
--
-- Adds the columns Gate 4 introduced in models.py:
--   * generations.progress_json  (TEXT)     — durable per-job progress payload
--   * generations.current_stage  (VARCHAR)  — durable short stage label
--   * batch_jobs.idempotency_key (VARCHAR)  — client idempotency key for
--     POST /api/batch/generate (double-submit creates one job)
--
-- Rules (same as 0001, enforced by backend/migrations/runner.py):
--   * idempotent: every ALTER TABLE ... ADD COLUMN is checked against
--     PRAGMA table_info first and skipped when the column already exists;
--     CREATE INDEX uses IF NOT EXISTS. Re-running the runner after
--     user_version = 2 applies nothing.
--   * additive only: no DROP, no data deletion, no constraint removal.
--   * ADD COLUMN forms are deliberately nullable: SQLite rejects adding a
--     NOT NULL column without a constant default.
--   * ORDER MATTERS: the CREATE UNIQUE INDEX comes AFTER the ALTER that
--     creates its column — an index on a still-missing column fails the
--     whole file (Gate 3 lesson, 0001 header).
--
-- The unique index is on (user_id, idempotency_key). SQLite treats NULLs
-- as distinct in a UNIQUE index, so rows with no key (NULL) never collide
-- with each other — only two rows for the same user with the same
-- non-NULL key conflict, which is exactly the double-submit the index
-- must reject.

-- ── Section 1: add the new columns ──────────────────────────────────────────

ALTER TABLE "generations" ADD COLUMN "progress_json" TEXT;
ALTER TABLE "generations" ADD COLUMN "current_stage" VARCHAR;
ALTER TABLE "batch_jobs" ADD COLUMN "idempotency_key" VARCHAR;

-- ── Section 2: indexes (after the columns they depend on) ──────────────────

CREATE UNIQUE INDEX IF NOT EXISTS "ix_batch_jobs_user_idempotency" ON "batch_jobs" ("user_id", "idempotency_key");
