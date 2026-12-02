-- 0008_phase4_reliability.sql — Phase 4, Gate 2 (production reliability).
-- Part 2 of the plan Appendix C migration: the render_stage_timings table
-- (one row per render stage per job; perf_counter spans in ms).
--
-- WHY A NEW FILE, NOT AN EXTENSION OF 0007: backend/migrations/runner.py
-- is whole-file versioned — files with a version <= PRAGMA user_version
-- are skipped and NEVER revisited (run_migrations_on_connection:
-- "if version <= previous: ... continue"). Gate 0 already applied 0007
-- on this VM's DB (user_version 7), so appending part 2 to
-- 0007_phase4_quality.sql would silently never apply on any DB that
-- already ran Gate 0. Part 2 therefore lives here as 0008, and
-- user_version advances 7 -> 8. This is a deliberate deviation from the
-- plan's "extend 0007" wording, recorded in the Gate 2 report with this
-- reason. Parts 3–4 of Appendix C (shot_scenes.template /
-- template_props_json, generations.qa_report_json) belong to later gates.
--
-- Rules (same as 0001–0007, enforced by backend/migrations/runner.py):
--   * idempotent: CREATE TABLE IF NOT EXISTS; CREATE INDEX uses
--     IF NOT EXISTS. Re-running the runner after user_version = 8
--     applies nothing.
--   * additive only: no DROP, no data deletion, no constraint removal.
--   * ORDER MATTERS: the index comes AFTER the CREATE TABLE that
--     defines its columns.
--   * This table has NO ORM model in backend/models.py by design (same
--     as remotion_benchmark_runs from Gate 0): the render worker and
--     the bench harness read and write it with plain SQL (see
--     backend/utils/render_stages.py). The migration tests therefore
--     exempt this table from the "migrated schema exactly matches
--     models.py" invariant, alongside the Gate 0 table.
--
-- Column notes (plan Appendix C, part 2):
--   * job_id is TEXT: a BatchJob uuid or a Generation id — the same
--     polymorphic convention as job_events (see utils/cost.py
--     record_job_event).
--   * stage is the worker stage name (plan_load, worker_checks,
--     slot_acquire, hero, tts_<provider>, asset_prep, assemble,
--     validation, finalize — see backend/utils/render_stages.py).
--   * started_at is a time.perf_counter() value (a monotonic span
--     start, NOT a wall-clock timestamp — it is only meaningful
--     paired with duration_ms from the same process).
--   * duration_ms is the stage wall time in milliseconds.
--   * detail is free-form (per-source scene counts for asset_prep,
--     provider for tts, credits for hero); NULL when there is nothing
--     to say.
--   * No unique constraint on (job_id, stage): a retried render
--     writes a second row for the same stage rather than silently
--     overwriting the first; the harness sums durations per stage.

CREATE TABLE IF NOT EXISTS render_stage_timings (
	id INTEGER NOT NULL,
	job_id TEXT NOT NULL,
	stage TEXT NOT NULL,
	started_at REAL NOT NULL,
	duration_ms REAL NOT NULL,
	detail TEXT,
	created_at DATETIME DEFAULT (CURRENT_TIMESTAMP),
	PRIMARY KEY (id)
);

-- ── Section 2: index (after the table it depends on) ───────────────────────

CREATE INDEX IF NOT EXISTS "ix_render_stage_timings_job_stage" ON "render_stage_timings" ("job_id", "stage");
