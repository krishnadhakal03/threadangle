"""Gate 9 — benchmark harness tests (Phase 3).

Covers ``scripts/bench/`` with mocked renders and mocked metrics —
no GPU, no model, no paid call, no network anywhere here:

  * ``run_bench`` records a row (mocked render + mocked metrics)
    with all Appendix C fields present;
  * ``--resume`` skips completed rows (a second run with the same
    pipeline/duration does not duplicate the row); without it a
    duplicate is a loud error;
  * ``sample_vram`` parses mocked nvidia-smi output correctly (max
    over samples) and errors clearly when nvidia-smi is absent;
  * ``report.py`` generates markdown from fixture rows (all 10
    present) containing every row; and REFUSES with missing rows,
    naming which are missing;
  * ``run_bench`` refuses a GPU pipeline on a GPU-less machine with
    a clear error (no silent CPU run mislabelled as a GPU run);
  * review recording (visual score 1–5, manual correction minutes)
    lands on the right row, and only on an existing row;
  * stage classification: GPU stages on P2, CPU stages on P1,
    cloud stages (Edge TTS, Runway hero) always cloud;
  * a failed render records NO benchmark row.

Scratch DBs only — the live backend/threadangle.db is never touched.
"""
from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
BENCH_DIR = BACKEND_DIR / "scripts" / "bench"
for _p in (str(BACKEND_DIR), str(BENCH_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault(
    "ENCRYPTION_KEY", "vCFWJC-V0zOgUtPquz3O33TOzSmZB7A-V4I5qHWEM8o="
)

import sample_vram  # noqa: E402
import report as bench_report  # noqa: E402
import run_bench  # noqa: E402
from migrations.runner import run_migrations  # noqa: E402
from run_bench import (  # noqa: E402
    EXPECTED_RUNS,
    BenchmarkError,
    NoGpuError,
    classify_stage_times,
    record_review,
    run_benchmark_row,
    script_hash,
)
from sample_vram import NoNvidiaSmiError, Sampler, parse_nvidia_smi_memory_used  # noqa: E402

MIGRATIONS_DIR = BACKEND_DIR / "migrations"


# ── Fixtures ───────────────────────────────────────────────────────────────


@pytest.fixture
def bench_db(tmp_path):
    """Scratch DB with all migrations applied (user_version 6)."""
    db_path = tmp_path / "bench.db"
    report = run_migrations(db_path, MIGRATIONS_DIR)
    assert report["current_version"] == 6
    return db_path


@pytest.fixture
def output_file(tmp_path):
    """A fake rendered MP4 (exactly 2.5 MB on disk)."""
    path = tmp_path / "bench_output.mp4"
    path.write_bytes(b"\x00" * int(2.5 * 1024 * 1024))
    return path


class FakeSampler:
    """Sampler stub: fixed peaks, no subprocess, no psutil."""

    def __init__(self, *, peak_vram_mb=5120, peak_ram_mb=9100):
        self._peaks = {"peak_vram_mb": peak_vram_mb, "peak_ram_mb": peak_ram_mb}

    def start(self):
        return None

    def stop(self):
        return dict(self._peaks, samples=3, vram_samples=3, ram_samples=3)


def make_render_fn(*, output_path, generation_id=7, status="done",
                   stage_times=None, job_id="batch-1", plan_id="plan-1",
                   error=None):
    """Mocked render: returns the result dict the real worker would."""
    calls = {"n": 0}

    def _render(pipeline, duration_s, *, user_id=None, plan_id=None, db_path=None):
        calls["n"] += 1
        return {
            "status": status,
            "stage_times": dict(stage_times) if stage_times is not None else {
                "plan": 1.5, "render": 42.0, "validate": 0.5,
            },
            "output_path": str(output_path) if output_path else None,
            "generation_id": generation_id,
            "job_id": job_id,
            "plan_id": plan_id or "plan-1",
            "error": error,
        }

    _render.calls = calls
    return _render


def _rows(db_path):
    conn = sqlite3.connect(str(db_path))
    try:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(
            "SELECT * FROM benchmark_runs ORDER BY id").fetchall()]
    finally:
        conn.close()


def _insert_fixture_rows(db_path, missing=()):
    """Insert one row per EXPECTED_RUNS except the `missing` triples."""
    conn = sqlite3.connect(str(db_path))
    try:
        run_bench.ensure_benchmark_table(conn)
        for pipeline, duration, occurrence in EXPECTED_RUNS:
            if (pipeline, duration, occurrence) in missing:
                continue
            run_bench.insert_row(conn, {
                "pipeline": pipeline, "duration_s": duration,
                "script_hash": script_hash(duration),
                "wall_s": 120.0, "gpu_s": 60.0, "cpu_s": 50.0, "cloud_s": 10.0,
                "peak_vram_mb": 6000, "peak_ram_mb": 11000, "render_s": 100.0,
                "failures": 0, "retries": 0, "cost_usd_actual": 0.0,
                "manual_correction_min": 2.0, "output_mb": 8.5,
                "visual_score": 4,
            })
    finally:
        conn.close()


# ── run_bench: row recording ───────────────────────────────────────────────


def test_run_bench_records_row_with_all_appendix_c_fields(bench_db, output_file):
    render = make_render_fn(output_path=output_file)
    row = run_benchmark_row(
        pipeline="P1", duration_s=30, db_path=bench_db,
        render_fn=render, sampler=FakeSampler(),
    )
    assert row["status"] == "done"
    assert render.calls["n"] == 1
    # Every Appendix C field is present on the recorded row.
    for field in (
        "pipeline", "duration_s", "script_hash", "wall_s", "gpu_s",
        "cpu_s", "cloud_s", "peak_vram_mb", "peak_ram_mb", "render_s",
        "failures", "retries", "cost_usd_actual",
        "manual_correction_min", "output_mb", "visual_score",
    ):
        assert field in row, f"missing Appendix C field: {field}"
    assert row["pipeline"] == "P1"
    assert row["duration_s"] == 30
    assert row["script_hash"] == script_hash(30)
    assert row["peak_vram_mb"] == 5120
    assert row["peak_ram_mb"] == 9100
    assert row["output_mb"] == 2.5
    assert row["failures"] == 0 and row["retries"] == 0
    # No ledger rows for the generation: zero cloud spend, not NULL.
    assert row["cost_usd_actual"] == 0.0
    # Review fields start NULL (scored after the run, on the phone).
    assert row["visual_score"] is None
    assert row["manual_correction_min"] is None
    assert row["wall_s"] >= 0
    # render_s is the mocked stage time the render reported (42.0s);
    # wall_s is the real time the mocked render took (~0s). In a real
    # run the render happens inside the wall timer, so render <= wall
    # holds there — the mock's stage times are declared, not measured.
    assert row["render_s"] == 42.0
    stored = _rows(bench_db)
    assert len(stored) == 1
    assert stored[0]["id"] == row["id"]


def test_run_bench_reads_failures_retries_and_cost_from_tables(bench_db, output_file):
    conn = sqlite3.connect(str(bench_db))
    try:
        # Ledger actuals for the render's generation (Runway hero, P3).
        conn.execute(
            "INSERT INTO cost_ledger (generation_id, provider, resource,"
            " planned_cost_usd, actual_cost_usd, credits_planned,"
            " credits_actual) VALUES (7, 'runway', 'hero', 0.40, 0.25,"
            " 10.0, 8.0)"
        )
        conn.execute(
            "INSERT INTO cost_ledger (generation_id, provider, resource,"
            " planned_cost_usd, actual_cost_usd) VALUES (7, 'elevenlabs',"
            " 'tts', 0.0, 0.10)"
        )
        # job_events for the run's batch/plan/generation ids.
        events = [
            ("batch-1", "tts", "failed", "edge tts timeout"),
            ("batch-1", "encode", "failed", "nvenc error"),
            ("batch-1", "retry", "done", "retrying encode"),
            ("plan-1", "assemble", "done", "retrying after timeout"),
            ("7", "shot-plan-render", "render-done", "ok"),
            ("other-batch", "tts", "failed", "not this run"),
        ]
        conn.executemany(
            "INSERT INTO job_events (job_id, stage, status, detail)"
            " VALUES (?, ?, ?, ?)",
            events,
        )
        conn.commit()
    finally:
        conn.close()
    render = make_render_fn(
        output_path=output_file,
        stage_times={"plan": 1.0, "render": 30.0, "hero": 8.0, "validate": 0.5},
    )
    # P3 is a GPU pipeline: the gate is mocked present here (the real
    # refusal is covered by test_gpu_pipeline_refuses_on_gpu_less_machine).
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            run_bench, "require_gpu_for_pipeline",
            lambda pipeline, **kw: {"available": True, "gpu_model": "RTX 5070"},
        )
        row = run_benchmark_row(
            pipeline="P3", duration_s=30, db_path=bench_db,
            render_fn=render, sampler=FakeSampler(),
        )
    assert row["status"] == "done"
    # Cost is the ledger ACTUALS summed (0.25 + 0.10), never the plan.
    assert row["cost_usd_actual"] == 0.35
    # Failures: 2 failed events on this run's ids; the other-batch
    # failure is not counted. Retries: 1 retry stage + 1 retry detail.
    assert row["failures"] == 2
    assert row["retries"] == 2


def test_run_bench_cost_null_when_actuals_not_yet_recorded(bench_db, output_file):
    conn = sqlite3.connect(str(bench_db))
    try:
        conn.execute(
            "INSERT INTO cost_ledger (generation_id, provider, resource,"
            " planned_cost_usd, actual_cost_usd) VALUES (7, 'runway',"
            " 'hero', 0.40, NULL)"
        )
        conn.commit()
    finally:
        conn.close()
    render = make_render_fn(output_path=output_file)
    row = run_benchmark_row(
        pipeline="P1", duration_s=60, db_path=bench_db,
        render_fn=render, sampler=FakeSampler(),
    )
    # Planned-only rows are not spend: actual stays NULL, never 0.40.
    assert row["cost_usd_actual"] is None


def test_failed_render_records_no_row(bench_db, output_file):
    render = make_render_fn(
        output_path=None, status="failed", error="hero generation failed"
    )
    with pytest.raises(BenchmarkError, match="no benchmark row recorded"):
        run_benchmark_row(
            pipeline="P1", duration_s=30, db_path=bench_db,
            render_fn=render, sampler=FakeSampler(),
        )
    assert _rows(bench_db) == []
    assert render.calls["n"] == 1


# ── --resume ───────────────────────────────────────────────────────────────


def test_resume_skips_completed_row_without_duplicating(bench_db, output_file):
    render = make_render_fn(output_path=output_file)
    first = run_benchmark_row(
        pipeline="P1", duration_s=30, db_path=bench_db,
        render_fn=render, sampler=FakeSampler(),
    )
    assert first["status"] == "done"
    second = run_benchmark_row(
        pipeline="P1", duration_s=30, db_path=bench_db, resume=True,
        render_fn=render, sampler=FakeSampler(),
    )
    assert second["status"] == "skipped"
    assert render.calls["n"] == 1  # the render never ran twice
    assert len(_rows(bench_db)) == 1


def test_duplicate_without_resume_is_a_loud_error(bench_db, output_file):
    render = make_render_fn(output_path=output_file)
    run_benchmark_row(
        pipeline="P1", duration_s=30, db_path=bench_db,
        render_fn=render, sampler=FakeSampler(),
    )
    with pytest.raises(BenchmarkError, match="already recorded.*--resume"):
        run_benchmark_row(
            pipeline="P1", duration_s=30, db_path=bench_db,
            render_fn=render, sampler=FakeSampler(),
        )
    assert len(_rows(bench_db)) == 1


def test_repeat_run_is_a_second_row_not_a_skip(bench_db, output_file):
    render = make_render_fn(output_path=output_file)
    # P2 is a GPU pipeline: the gate is mocked present here (the real
    # refusal is covered by test_gpu_pipeline_refuses_on_gpu_less_machine).
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            run_bench, "require_gpu_for_pipeline",
            lambda pipeline, **kw: {"available": True, "gpu_model": "RTX 5070"},
        )
        run_benchmark_row(
            pipeline="P2", duration_s=30, db_path=bench_db, occurrence=1,
            render_fn=render, sampler=FakeSampler(),
        )
        # The P2/30s repeat (occurrence 2) is a NEW row, not a resume-skip.
        repeat = run_benchmark_row(
            pipeline="P2", duration_s=30, db_path=bench_db, occurrence=2,
            render_fn=render, sampler=FakeSampler(),
        )
    assert repeat["status"] == "done"
    assert len(_rows(bench_db)) == 2
    # ... and a third P2/30s run is refused (only one repeat exists).
    with pytest.raises(BenchmarkError, match="occurrence must be 1 or 2"):
        run_benchmark_row(
            pipeline="P2", duration_s=30, db_path=bench_db, occurrence=3,
            render_fn=render, sampler=FakeSampler(),
        )
    # Occurrence 2 is meaningless for any other pipeline/duration.
    with pytest.raises(BenchmarkError, match="only for the P2/30s repeat"):
        run_benchmark_row(
            pipeline="P1", duration_s=60, db_path=bench_db, occurrence=2,
            render_fn=render, sampler=FakeSampler(),
        )


# ── GPU refusal ────────────────────────────────────────────────────────────


def test_gpu_pipeline_refuses_on_gpu_less_machine(bench_db, output_file):
    """This VM has no GPU: the REAL probe must refuse P2 loudly."""
    render = make_render_fn(output_path=output_file)
    with pytest.raises(NoGpuError, match="needs a GPU but this machine"):
        run_benchmark_row(
            pipeline="P2", duration_s=30, db_path=bench_db,
            render_fn=render, sampler=FakeSampler(),
        )
    assert render.calls["n"] == 0  # the render never started
    assert _rows(bench_db) == []


def test_gpu_pipeline_refusal_names_the_missing_hardware():
    with pytest.raises(NoGpuError, match="nvidia-smi not found"):
        run_bench.require_gpu_for_pipeline(
            "P2",
            capability={"available": False, "reason": "nvidia-smi not found"},
        )
    with pytest.raises(NoGpuError, match="LOCAL_GPU_ENABLED=off"):
        run_bench.require_gpu_for_pipeline(
            "P3",
            capability={
                "available": False,
                "reason": "LOCAL_GPU_ENABLED=off (GPU disabled by configuration)",
            },
        )


def test_gpu_pipeline_runs_when_capability_says_gpu_present(bench_db, output_file):
    """With a (mocked) GPU present, P2 records a row — the gate is a
    check on the hardware, not a blanket refusal."""
    render = make_render_fn(output_path=output_file)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            run_bench, "require_gpu_for_pipeline",
            lambda pipeline, **kw: {"available": True, "gpu_model": "RTX 5070"},
        )
        row = run_benchmark_row(
            pipeline="P2", duration_s=30, db_path=bench_db,
            render_fn=render, sampler=FakeSampler(),
        )
    assert row["status"] == "done"
    assert render.calls["n"] == 1


def test_p1_needs_no_gpu(bench_db, output_file):
    """P1 (CPU hybrid) runs on a GPU-less machine — the gate only
    guards P2/P3."""
    render = make_render_fn(output_path=output_file)
    row = run_benchmark_row(
        pipeline="P1", duration_s=30, db_path=bench_db,
        render_fn=render, sampler=FakeSampler(),
    )
    assert row["status"] == "done"


# ── Stage classification ───────────────────────────────────────────────────


def test_classify_stage_times_buckets_by_pipeline():
    gpu, cpu, cloud = classify_stage_times(
        {"whisper": 10.0, "encode": 5.0, "sdxl": 20.0, "plan": 2.0,
         "tts_edge": 8.0, "hero": 12.0, "validate": 1.0},
        "P2",
    )
    assert (gpu, cpu, cloud) == (35.0, 3.0, 20.0)
    gpu, cpu, cloud = classify_stage_times(
        {"whisper": 10.0, "encode": 5.0, "plan": 2.0,
         "tts_edge": 8.0, "validate": 1.0},
        "P1",
    )
    assert (gpu, cpu, cloud) == (0.0, 18.0, 8.0)


def test_classify_render_phase_by_pipeline_dominant_compute():
    # The default render function's single timed worker call is
    # attributed to the pipeline's dominant compute (see module doc).
    assert classify_stage_times({"render": 60.0}, "P1") == (0.0, 60.0, 0.0)
    assert classify_stage_times({"render": 60.0}, "P2") == (60.0, 0.0, 0.0)
    assert classify_stage_times({"render": 60.0}, "P3") == (60.0, 0.0, 0.0)


# ── Scripts ────────────────────────────────────────────────────────────────


def test_benchmark_scripts_are_fixed_and_distinct_per_duration():
    assert set(run_bench.BENCH_SCRIPTS) == {30, 60, 90}
    assert len({script_hash(d) for d in (30, 60, 90)}) == 3
    # Same script text every call — the hash is reproducible.
    assert script_hash(30) == script_hash(30)
    # The hook is identical across durations (same words, same hook).
    assert run_bench.BENCH_SCRIPTS[30].split(".")[0] == \
        run_bench.BENCH_SCRIPTS[60].split(".")[0] == \
        run_bench.BENCH_SCRIPTS[90].split(".")[0]
    # Longer durations carry more words, in order.
    assert (run_bench.script_words(30) < run_bench.script_words(60)
            < run_bench.script_words(90))


def test_expected_runs_are_ten():
    assert len(EXPECTED_RUNS) == 10
    assert EXPECTED_RUNS.count(("P2", 30, 1)) == 1
    assert EXPECTED_RUNS.count(("P2", 30, 2)) == 1
    matrix = {(p, d) for p, d, _ in EXPECTED_RUNS}
    assert matrix == {(p, d) for p in ("P1", "P2", "P3") for d in (30, 60, 90)}


# ── sample_vram ────────────────────────────────────────────────────────────


def test_parse_nvidia_smi_memory_used():
    assert parse_nvidia_smi_memory_used("5120\n") == 5120
    assert parse_nvidia_smi_memory_used("\n  7323 MiB\n") == 7323
    assert parse_nvidia_smi_memory_used("8192") == 8192
    assert parse_nvidia_smi_memory_used("") is None
    assert parse_nvidia_smi_memory_used("\n\n") is None
    assert parse_nvidia_smi_memory_used("N/A\n") is None


def test_query_vram_parses_mocked_nvidia_smi(monkeypatch):
    monkeypatch.setattr(
        sample_vram, "find_nvidia_smi", lambda: "/usr/bin/nvidia-smi"
    )
    monkeypatch.setattr(
        sample_vram.subprocess, "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout=" 6144\n", stderr=""),
    )
    assert sample_vram.query_vram_mb() == 6144


def test_query_vram_errors_clearly_when_nvidia_smi_absent(monkeypatch):
    monkeypatch.setattr(sample_vram, "find_nvidia_smi", lambda: None)
    with pytest.raises(NoNvidiaSmiError, match="nvidia-smi not found on PATH"):
        sample_vram.query_vram_mb()


def test_query_vram_errors_clearly_on_unparsable_output(monkeypatch):
    monkeypatch.setattr(
        sample_vram, "find_nvidia_smi", lambda: "/usr/bin/nvidia-smi"
    )
    monkeypatch.setattr(
        sample_vram.subprocess, "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout="garbage\n", stderr=""),
    )
    with pytest.raises(NoNvidiaSmiError, match="no parseable memory.used"):
        sample_vram.query_vram_mb()


def test_sampler_records_max_over_samples(monkeypatch):
    import itertools

    # Cycle: the sampler thread keeps sampling until stop() — a plain
    # iterator would raise StopIteration in the thread.
    vram_values = itertools.cycle([4000, 6200, 5800])
    ram_values = itertools.cycle([8000, 9100, 8700])
    monkeypatch.setattr(
        sample_vram, "query_vram_mb", lambda *a, **k: next(vram_values)
    )
    monkeypatch.setattr(
        sample_vram, "query_ram_used_mb", lambda: next(ram_values)
    )
    sampler = Sampler(interval_s=0.05, require_vram=False)
    sampler.start()
    # Let the thread take a few samples, then stop.
    import time as _time
    _time.sleep(0.25)
    peaks = sampler.stop()
    assert peaks["peak_vram_mb"] == 6200
    assert peaks["peak_ram_mb"] == 9100
    assert peaks["samples"] >= 3


def test_sampler_require_vram_fails_fast_without_nvidia_smi(monkeypatch):
    monkeypatch.setattr(sample_vram, "find_nvidia_smi", lambda: None)
    sampler = Sampler(interval_s=2.0, require_vram=True)
    with pytest.raises(NoNvidiaSmiError, match="nvidia-smi not found"):
        sampler.start()


def test_sampler_without_vram_still_samples_ram(monkeypatch):
    monkeypatch.setattr(sample_vram, "find_nvidia_smi", lambda: None)
    monkeypatch.setattr(sample_vram, "query_ram_used_mb", lambda: 8500)
    sampler = Sampler(interval_s=0.05, require_vram=False)
    sampler.start()
    peaks = sampler.stop()
    assert peaks["peak_vram_mb"] is None
    assert peaks["peak_ram_mb"] == 8500


def test_sample_vram_cli_errors_clearly_without_gpu(monkeypatch, capsys):
    monkeypatch.setattr(sample_vram, "find_nvidia_smi", lambda: None)
    code = sample_vram.main(["--duration", "1"])
    assert code == 2
    assert "nvidia-smi not found" in capsys.readouterr().err


# ── Review recording ───────────────────────────────────────────────────────


def test_record_review_lands_on_the_right_row(bench_db):
    _insert_fixture_rows(bench_db)
    conn = sqlite3.connect(str(bench_db))
    try:
        updated = record_review(
            conn, pipeline="P2", duration_s=30, occurrence=2,
            visual_score=5, manual_correction_min=7.5,
        )
    finally:
        conn.close()
    rows = _rows(bench_db)
    p2_30 = [r for r in rows if r["pipeline"] == "P2" and r["duration_s"] == 30]
    assert len(p2_30) == 2
    assert p2_30[0]["visual_score"] == 4  # the first run is untouched
    assert p2_30[1]["visual_score"] == 5
    assert p2_30[1]["manual_correction_min"] == 7.5
    assert updated["id"] == p2_30[1]["id"]


def test_record_review_refuses_bad_score_and_missing_row(bench_db):
    _insert_fixture_rows(bench_db)
    conn = sqlite3.connect(str(bench_db))
    try:
        with pytest.raises(BenchmarkError, match="visual_score must be 1–5"):
            record_review(conn, pipeline="P1", duration_s=30, visual_score=6)
        with pytest.raises(BenchmarkError, match="no benchmark row"):
            record_review(conn, pipeline="P3", duration_s=90, occurrence=2,
                          visual_score=4)
        with pytest.raises(BenchmarkError, match="nothing to record"):
            record_review(conn, pipeline="P1", duration_s=30)
    finally:
        conn.close()


# ── report.py ──────────────────────────────────────────────────────────────


def test_report_generates_from_complete_fixture_rows(bench_db, tmp_path):
    _insert_fixture_rows(bench_db)
    out = tmp_path / "benchmark-report.md"
    written = bench_report.generate_report(bench_db, out)
    assert written == out
    text = out.read_text(encoding="utf-8")
    # Every row is in the report: all 3 pipelines x all 3 durations,
    # plus the P2/30s repeat (two P2/30s lines).
    for pipeline in ("P1", "P2", "P3"):
        for duration in (30, 60, 90):
            assert f"| {pipeline} | {duration}s |" in text
    assert text.count("| P2 | 30s |") == 2
    # Pass bars + RAM decision are present and measured.
    assert "§6.5 pass bars" in text
    assert "RAM decision" in text
    assert "16GB sufficient" in text
    assert "What this does NOT prove" in text


def test_report_refuses_with_missing_rows_naming_them(bench_db, tmp_path):
    _insert_fixture_rows(
        bench_db, missing={("P3", 90, 1), ("P2", 30, 2), ("P1", 60, 1)}
    )
    out = tmp_path / "benchmark-report.md"
    with pytest.raises(
        bench_report.IncompleteBenchmarkError,
        match=r"P1/60s.*P3/90s.*P2/30s \(repeat\)",
    ) as excinfo:
        bench_report.generate_report(bench_db, out)
    assert ("P3", 90, 1) in excinfo.value.missing
    assert ("P2", 30, 2) in excinfo.value.missing
    assert ("P1", 60, 1) in excinfo.value.missing
    assert not out.exists()  # no half-report is written


def test_report_cli_exits_nonzero_on_missing_rows(bench_db, tmp_path, capsys):
    _insert_fixture_rows(bench_db, missing={("P2", 60, 1)})
    code = bench_report.main(
        ["--db", str(bench_db), "--out", str(tmp_path / "r.md")]
    )
    assert code == 1
    assert "P2/60s" in capsys.readouterr().err


def test_report_flags_ram_over_limit(bench_db, tmp_path):
    _insert_fixture_rows(bench_db)
    conn = sqlite3.connect(str(bench_db))
    try:
        conn.execute(
            "UPDATE benchmark_runs SET peak_ram_mb = 14200 "
            "WHERE pipeline = 'P2' AND duration_s = 90"
        )
        conn.commit()
    finally:
        conn.close()
    out = tmp_path / "benchmark-report.md"
    bench_report.generate_report(bench_db, out)
    text = out.read_text(encoding="utf-8")
    assert "32GB REQUIRED before Phase 4" in text
    assert "RAM ≤ 13 GB | **FAIL**" in text


def test_report_shows_pending_visual_scores(bench_db, tmp_path):
    _insert_fixture_rows(bench_db)
    conn = sqlite3.connect(str(bench_db))
    try:
        conn.execute("UPDATE benchmark_runs SET visual_score = NULL")
        conn.commit()
    finally:
        conn.close()
    out = tmp_path / "benchmark-report.md"
    bench_report.generate_report(bench_db, out)
    text = out.read_text(encoding="utf-8")
    assert "Visual scores pending" in text
    assert "PENDING" in text
