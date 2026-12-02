-- 0003_cost_ledger.sql — ThreadAngle cost integrity (Phase 1, Gate 5).
--
-- Adds the tables Gate 5 introduced in models.py:
--   * cost_ledger (CostLedger) — one row per (generation, provider)
--     charge: planned estimate AND actual (post-call) figure side by
--     side, so a preview estimate can never silently become the
--     recorded spend. Written ONLY through utils.cost.record_costs().
--   * job_events (JobEvents) — durable per-job event log (batch
--     done/failed/cancelled, generation cancelled, ...). Written
--     through utils.cost.record_job_event().
--
-- Rules (same as 0001/0002, enforced by backend/migrations/runner.py):
--   * idempotent: CREATE TABLE IF NOT EXISTS; CREATE [UNIQUE] INDEX
--     uses IF NOT EXISTS. Re-running the runner after user_version = 3
--     applies nothing.
--   * additive only: no DROP, no data deletion, no constraint removal.
--   * ORDER MATTERS: the indexes come AFTER the CREATE TABLEs that
--     define their columns (Gate 3 lesson, 0001 header).
--   * The CREATE TABLE statements are verbatim what
--     Base.metadata.create_all emits for these two models (same as
--     0001), so a DB built by migrations matches a DB built by
--     create_all.
--
-- Idempotency (cost side of readiness A9; same mechanism as Gate 4's
-- BatchJob key, applied to costs): ix_cost_ledger_generation_provider_
-- resource is UNIQUE on (generation_id, provider, resource). A retried
-- or duplicate submission re-records the SAME row — record_costs()
-- upserts on that key — so one job can never produce two sets of cost
-- records. SQLite treats NULLs as distinct in a UNIQUE index, but
-- none of the three key columns is nullable here, so the uniqueness
-- is total.

-- ── Section 1: create the new tables ────────────────────────────────────────

CREATE TABLE IF NOT EXISTS cost_ledger (
	id INTEGER NOT NULL,
	generation_id INTEGER NOT NULL,
	provider VARCHAR NOT NULL,
	resource VARCHAR NOT NULL,
	planned_cost_usd FLOAT,
	actual_cost_usd FLOAT,
	credits_planned FLOAT,
	credits_actual FLOAT,
	recorded_at DATETIME DEFAULT (CURRENT_TIMESTAMP),
	PRIMARY KEY (id),
	FOREIGN KEY(generation_id) REFERENCES generations (id)
);

CREATE TABLE IF NOT EXISTS job_events (
	id INTEGER NOT NULL,
	job_id VARCHAR NOT NULL,
	stage VARCHAR NOT NULL,
	status VARCHAR NOT NULL,
	detail TEXT,
	created_at DATETIME DEFAULT (CURRENT_TIMESTAMP),
	PRIMARY KEY (id)
);

-- ── Section 2: indexes (after the tables they depend on) ───────────────────

CREATE INDEX IF NOT EXISTS "ix_cost_ledger_generation_provider" ON "cost_ledger" ("generation_id", "provider");
CREATE UNIQUE INDEX IF NOT EXISTS "ix_cost_ledger_generation_provider_resource" ON "cost_ledger" ("generation_id", "provider", "resource");
CREATE INDEX IF NOT EXISTS "ix_cost_ledger_id" ON "cost_ledger" ("id");
CREATE INDEX IF NOT EXISTS "ix_job_events_id" ON "job_events" ("id");
CREATE INDEX IF NOT EXISTS "ix_job_events_job_created" ON "job_events" ("job_id", "created_at");
