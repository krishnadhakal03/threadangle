-- 0006_benchmark_runs.sql — Phase 3, Gate 9 (benchmark harness).
--
-- Adds the benchmark_runs table (plan §6, Appendix C): one row per
-- benchmark run. The 10 runs are 3 pipelines (P1/P2/P3) x 3 durations
-- (30/60/90s) plus 1 repeat of the 30s local-only (P2) run — so the
-- table deliberately has NO unique constraint on
-- (pipeline, duration_s): the repeat is a second row with the same
-- pipeline and duration. The report generator (scripts/bench/
-- report.py) is what enforces the 10-row completeness rule.
--
-- Rules (same as 0001–0005, enforced by backend/migrations/runner.py):
--   * idempotent: CREATE TABLE IF NOT EXISTS; CREATE INDEX uses
--     IF NOT EXISTS. Re-running the runner after user_version = 6
--     applies nothing.
--   * additive only: no DROP, no data deletion, no constraint removal.
--   * ORDER MATTERS: the indexes come AFTER the CREATE TABLE that
--     defines their columns.
--   * The CREATE TABLE statement is verbatim what
--     Base.metadata.create_all emits for the BenchmarkRun model, so a
--     DB built by migrations matches a DB built by create_all.
--
-- Column notes (Appendix C):
--   * visual_score is 1–5 and NULL until the user scores the run on
--     the phone (phone-frame overlay, pause test).
--   * manual_correction_min is NULL until the review records how many
--     minutes were spent fixing the video by hand.
--   * cost_usd_actual is the ledger actual (never an estimate); it is
--     0.0 when the run's generation has no ledger rows at all (zero
--     cloud spend) and NULL when ledger rows exist but no actuals
--     have been recorded yet.
--   * wall_s / gpu_s / cpu_s / cloud_s / render_s are measured with
--     timestamps around each stage by scripts/bench/run_bench.py,
--     never estimated afterwards.

CREATE TABLE IF NOT EXISTS benchmark_runs (
	id INTEGER NOT NULL,
	pipeline VARCHAR NOT NULL,
	duration_s INTEGER NOT NULL,
	script_hash VARCHAR NOT NULL,
	wall_s FLOAT,
	gpu_s FLOAT,
	cpu_s FLOAT,
	cloud_s FLOAT,
	peak_vram_mb INTEGER,
	peak_ram_mb INTEGER,
	render_s FLOAT,
	failures INTEGER,
	retries INTEGER,
	cost_usd_actual FLOAT,
	manual_correction_min FLOAT,
	output_mb FLOAT,
	visual_score INTEGER,
	created_at DATETIME DEFAULT (CURRENT_TIMESTAMP),
	PRIMARY KEY (id)
);

-- ── Section 2: indexes (after the table they depend on) ─────────────────────

CREATE INDEX IF NOT EXISTS "ix_benchmark_runs_pipeline_duration" ON "benchmark_runs" ("pipeline", "duration_s");
CREATE INDEX IF NOT EXISTS "ix_benchmark_runs_id" ON "benchmark_runs" ("id");
