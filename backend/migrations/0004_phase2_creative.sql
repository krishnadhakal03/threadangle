-- 0004_phase2_creative.sql — ThreadAngle creative intelligence (Phase 2).
--
-- Adds the tables Phase 2 introduces in models.py. This file lands
-- ONCE and is EXTENDED by Gate 4 with shot_plans / shot_scenes before
-- it has ever run on a real DB (plan §Gate 1 / §Gate 4: "the migration
-- lands once, covering Gates 1+4"). Gate 1 creates ONLY the hook_sets
-- table here; Gate 4 appends the Shot Plan tables to THIS file while
-- user_version is still 3 everywhere it matters — on this VM only
-- scratch DBs are migrated, never the live backend/threadangle.db.
-- If this file has already applied (user_version >= 4) on a real DB,
-- Gate 4 must NOT extend it — it must ship a new 0005 instead.
--
-- Gate 1 (this file, now):
--   * hook_sets (HookSet) — one set of 5 scored hooks per topic:
--     hooks_json (5 hooks with scores + per-dimension reasoning),
--     picked_hook_idx, topic, generation_id (nullable: NULL for a
--     dry-run set, which spends $0 and writes no ledger row; the
--     Generation row created as the cost-ledger anchor for a live
--     Haiku call otherwise).
--
-- Gate 4 (appended later, before any real DB has run this file):
--   * shot_plans, shot_scenes (see plan §Gate 4 for columns).
--
-- Rules (same as 0001/0002/0003, enforced by backend/migrations/runner.py):
--   * idempotent: CREATE TABLE IF NOT EXISTS; CREATE INDEX uses
--     IF NOT EXISTS. Re-running the runner after user_version = 4
--     applies nothing.
--   * additive only: no DROP, no data deletion, no constraint removal.
--   * ORDER MATTERS: the indexes come AFTER the CREATE TABLE that
--     defines their columns (Gate 3 lesson, 0001 header).
--   * The CREATE TABLE statement is verbatim what
--     Base.metadata.create_all emits for HookSet (same as 0001/0003),
--     except func.now() is spelled DEFAULT (CURRENT_TIMESTAMP) as in
--     0003 — the SQLite spelling — so a DB built by migrations
--     matches a DB built by create_all.

-- ── Section 1: create the new table ─────────────────────────────────────────

CREATE TABLE IF NOT EXISTS hook_sets (
	id VARCHAR NOT NULL,
	user_id INTEGER NOT NULL,
	generation_id INTEGER,
	topic VARCHAR NOT NULL,
	hooks_json TEXT NOT NULL,
	picked_hook_idx INTEGER,
	created_at DATETIME DEFAULT (CURRENT_TIMESTAMP),
	PRIMARY KEY (id),
	FOREIGN KEY(user_id) REFERENCES users (id),
	FOREIGN KEY(generation_id) REFERENCES generations (id)
);

-- ── Section 2: indexes (after the table they depend on) ────────────────────

CREATE INDEX IF NOT EXISTS "ix_hook_sets_id" ON "hook_sets" ("id");
CREATE INDEX IF NOT EXISTS "ix_hook_sets_user_id" ON "hook_sets" ("user_id");
CREATE INDEX IF NOT EXISTS "ix_hook_sets_generation_id" ON "hook_sets" ("generation_id");
