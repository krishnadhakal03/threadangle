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
--   Gate 4 extension verified 2026-12-02: the live VM DB
--   (backend/threadangle.db) is still at user_version 0 and has never
--   booted post-Phase-1, and 0004 has only ever run on scratch test
--   DBs — so extending THIS file (not shipping a 0005) is still valid.
--   The CREATE TABLE statements below are verbatim what
--   Base.metadata.create_all emits for ShotPlan / ShotScene, except
--   func.now() is spelled DEFAULT (CURRENT_TIMESTAMP) as in 0003.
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

-- ── Gate 4: shot_plans + shot_scenes ────────────────────────────────────────
-- One editable Shot Plan per creative chain run, with one row per
-- scene. asset_source is the Phase 2 enum only
-- (stock|motion-plate|runway); asset_status starts at "unmatched"
-- until the Asset Router (Gate 5) resolves it. Generation keeps no
-- new columns — the approved plan is mirrored into its legacy
-- video_plan_json / video_scenes_json on render.

CREATE TABLE IF NOT EXISTS shot_plans (
	id VARCHAR NOT NULL,
	generation_id INTEGER,
	user_id INTEGER NOT NULL,
	topic VARCHAR NOT NULL,
	format VARCHAR NOT NULL,
	status VARCHAR,
	hook_id VARCHAR,
	story_json TEXT,
	evidence_json TEXT,
	planned_duration_s FLOAT,
	measured_duration_s FLOAT,
	created_at DATETIME DEFAULT (CURRENT_TIMESTAMP),
	updated_at DATETIME DEFAULT (CURRENT_TIMESTAMP),
	PRIMARY KEY (id),
	FOREIGN KEY(generation_id) REFERENCES generations (id),
	FOREIGN KEY(user_id) REFERENCES users (id),
	FOREIGN KEY(hook_id) REFERENCES hook_sets (id)
);

CREATE TABLE IF NOT EXISTS shot_scenes (
	id INTEGER NOT NULL,
	shot_plan_id VARCHAR NOT NULL,
	idx INTEGER NOT NULL,
	start_s FLOAT NOT NULL,
	end_s FLOAT NOT NULL,
	part VARCHAR NOT NULL,
	narration_text TEXT NOT NULL,
	on_screen_text TEXT,
	visual_description TEXT,
	keywords TEXT,
	energy VARCHAR,
	asset_source VARCHAR,
	asset_ref TEXT,
	asset_status VARCHAR NOT NULL,
	fallback_reason TEXT,
	visual_score INTEGER,
	credits_cost FLOAT,
	approved BOOLEAN,
	user_edited BOOLEAN,
	PRIMARY KEY (id),
	FOREIGN KEY(shot_plan_id) REFERENCES shot_plans (id)
);

CREATE INDEX IF NOT EXISTS "ix_shot_plans_id" ON "shot_plans" ("id");
CREATE INDEX IF NOT EXISTS "ix_shot_plans_user_id" ON "shot_plans" ("user_id");
CREATE INDEX IF NOT EXISTS "ix_shot_plans_generation_id" ON "shot_plans" ("generation_id");
CREATE INDEX IF NOT EXISTS "ix_shot_plans_hook_id" ON "shot_plans" ("hook_id");
CREATE INDEX IF NOT EXISTS "ix_shot_scenes_id" ON "shot_scenes" ("id");
CREATE INDEX IF NOT EXISTS "ix_shot_scenes_shot_plan_id" ON "shot_scenes" ("shot_plan_id");
