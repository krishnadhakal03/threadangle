-- 0007_phase4_quality.sql — Phase 4, Gate 0 (benchmark design +
-- toolchain probe). Part 1 ONLY of the plan Appendix C migration:
-- the remotion_benchmark_runs table (one row per benchmark render).
--
-- Parts 2–4 (render_stage_timings, shot_scenes.template /
-- template_props_json, generations.qa_report_json) belong to later
-- gates and are NOT in this file — each part is independently
-- verifiable and lands with its own gate.
--
-- Rules (same as 0001–0006, enforced by backend/migrations/runner.py):
--   * idempotent: CREATE TABLE IF NOT EXISTS; CREATE INDEX uses
--     IF NOT EXISTS. Re-running the runner after user_version = 7
--     applies nothing.
--   * additive only: no DROP, no data deletion, no constraint removal.
--   * ORDER MATTERS: the index comes AFTER the CREATE TABLE that
--     defines its columns.
--   * This table has NO ORM model in backend/models.py by design:
--     Gate 0 forbids Remotion integration code anywhere outside
--     remotion/, backend/scripts/bench/run_remotion_bench.py and
--     backend/tests/test_remotion_benchmark.py, so the harness reads
--     and writes it with plain sqlite3 (see run_remotion_bench.py).
--     The migration tests therefore exempt this one table from the
--     "migrated schema exactly matches models.py" invariant.
--
-- Column notes (plan §6.4, Appendix C):
--   * pipeline is ffmpeg-only | remotion-only | remotion-ffmpeg
--     (the three §6.3 pipelines; 15 rows total = 5 scenes x 3).
--   * scene is title-card | kinetic-caption | stat-beat |
--     transition | end-card (the five §6.2 fixed scenes).
--   * visual_score is 1–5 and NULL until the user scores the
--     segment on the phone (phone-frame overlay, pause test).
--   * safe_zone_pass is NULL until the rendered frames are checked
--     (text >=220px below the top edge, >=500px above the bottom).
--   * typography_ease is 1–5 and NULL until the reviewer records it
--     (caption/typography ease + the reason, in notes).
--   * The table deliberately has NO unique constraint on
--     (pipeline, scene): the harness's completeness rule (15 rows)
--     is enforced by run_remotion_bench.py --review-only / the
--     report path, same as report.py enforces the 10-row rule for
--     benchmark_runs — and a re-run of one scene must be able to
--     add a second row rather than silently overwriting the first.

CREATE TABLE IF NOT EXISTS remotion_benchmark_runs (
	id INTEGER NOT NULL,
	pipeline VARCHAR NOT NULL,
	scene VARCHAR NOT NULL,
	duration_s REAL NOT NULL,
	wall_time_s REAL,
	peak_ram_mb REAL,
	peak_cpu_pct REAL,
	visual_score INTEGER,
	safe_zone_pass BOOLEAN,
	typography_ease INTEGER,
	notes TEXT,
	created_at DATETIME DEFAULT (CURRENT_TIMESTAMP),
	PRIMARY KEY (id)
);

-- ── Section 2: index (after the table it depends on) ───────────────────────

CREATE INDEX IF NOT EXISTS "ix_remotion_benchmark_runs_pipeline_scene" ON "remotion_benchmark_runs" ("pipeline", "scene");
