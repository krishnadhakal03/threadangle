"""Gate 4 — NVENC encode tier (Phase 3).

Encoder selection (mocked capability probe — the probe is the unit
under test, not the hardware): NVENC listed + GPU present ->
``h264_nvenc``; NVENC absent -> ``libx264``; NVENC listed but NO
GPU/driver -> ``libx264`` (the live VM finding: this VM's ffmpeg
lists ``h264_nvenc`` yet a real encode fails with ``Cannot load
libcuda.so.1`` — listing alone must never select NVENC);
``VIDEO_ENCODER=cpu`` -> ``libx264`` even with NVENC present. The
real, unmocked capability on this VM is also asserted (libx264).

``validate_output``: a good file passes; a wrong-size file, a
silent file and a short file each fail with a NAMED reason. All
bad fixtures are built with real ffmpeg, so the failures are
genuine, not mocked.

Assembly (mocked encoder selection only — the encode itself is
real ffmpeg where the binary can do it): the ffmpeg command built
for a mocked-NVENC selection carries ``h264_nvenc`` + ``p4``/``cq``;
a mocked-NVENC assembly on this VM still produces a valid MP4 via
the existing libx264 fallback — the fallback is asserted, never a
claimed NVENC encode.

Worker wiring: a validation failure after assembly marks the plan
``failed`` with the ffprobe reason on ``ShotPlan.error_message``
(Gate 1 column) — never a silently broken MP4 marked done.

No model is downloaded by any test in this file; no network is
used (real ffmpeg/ffprobe subprocesses only, which are local).
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault(
    "ENCRYPTION_KEY", "vCFWJC-V0zOgUtPquz3O33TOzSmZB7A-V4I5qHWEM8o="
)

from utils import video_encoder  # noqa: E402
from utils.video_encoder import (  # noqa: E402
    get_encoder,
    normalize_output_duration,
    validate_output,
)

NVENC_CAPABILITY = {
    "available": True,
    "nvenc_available": True,
    "torch_cuda_available": True,
    "gpu_model": "NVIDIA GeForce RTX 5070 Laptop GPU",
    "ffmpeg_available": True,
}
NO_NVENC_CAPABILITY = {
    "available": False,
    "nvenc_available": False,
    "torch_cuda_available": False,
    "gpu_model": None,
    "ffmpeg_available": True,
}
# This VM's real shape: ffmpeg lists h264_nvenc, no driver/GPU.
LISTED_BUT_NO_GPU_CAPABILITY = {
    "available": False,
    "nvenc_available": True,
    "torch_cuda_available": False,
    "gpu_model": None,
    "ffmpeg_available": True,
}


def _fake_capability(capability):
    def _fake():
        return dict(capability)

    return _fake


# ── Encoder selection ─────────────────────────────────────────────────

def test_nvenc_present_and_gpu_present_selects_nvenc(monkeypatch):
    monkeypatch.setattr(
        video_encoder,
        "get_gpu_capability",
        _fake_capability(NVENC_CAPABILITY),
    )
    monkeypatch.delenv("VIDEO_ENCODER", raising=False)
    assert get_encoder() == (
        "h264_nvenc",
        ["-preset", "p4", "-cq", "23", "-pix_fmt", "yuv420p"],
    )


def test_nvenc_absent_selects_libx264(monkeypatch):
    monkeypatch.setattr(
        video_encoder,
        "get_gpu_capability",
        _fake_capability(NO_NVENC_CAPABILITY),
    )
    monkeypatch.delenv("VIDEO_ENCODER", raising=False)
    assert get_encoder() == (
        "libx264",
        ["-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p"],
    )


def test_nvenc_listed_but_no_gpu_selects_libx264(monkeypatch):
    """The live VM finding: ``ffmpeg -encoders`` lists h264_nvenc
    here, but a real encode fails (``Cannot load libcuda.so.1``).
    Listing alone must never select NVENC."""
    monkeypatch.setattr(
        video_encoder,
        "get_gpu_capability",
        _fake_capability(LISTED_BUT_NO_GPU_CAPABILITY),
    )
    monkeypatch.delenv("VIDEO_ENCODER", raising=False)
    assert get_encoder()[0] == "libx264"


def test_real_vm_capability_selects_libx264():
    """Unmocked: this VM has no GPU/driver, so the real probe must
    select libx264 even though its ffmpeg lists h264_nvenc."""
    assert get_encoder()[0] == "libx264"


def test_video_encoder_cpu_forces_libx264_even_with_nvenc(monkeypatch):
    monkeypatch.setattr(
        video_encoder,
        "get_gpu_capability",
        _fake_capability(NVENC_CAPABILITY),
    )
    monkeypatch.setenv("VIDEO_ENCODER", "cpu")
    assert get_encoder()[0] == "libx264"


def test_capability_probe_failure_degrades_to_libx264(monkeypatch):
    def _boom():
        raise RuntimeError("probe exploded")

    monkeypatch.setattr(video_encoder, "get_gpu_capability", _boom)
    monkeypatch.delenv("VIDEO_ENCODER", raising=False)
    assert get_encoder()[0] == "libx264"


def test_quality_param_flows_to_crf_and_cq(monkeypatch):
    monkeypatch.setattr(
        video_encoder,
        "get_gpu_capability",
        _fake_capability(NVENC_CAPABILITY),
    )
    monkeypatch.delenv("VIDEO_ENCODER", raising=False)
    assert get_encoder(quality="20") == (
        "h264_nvenc",
        ["-preset", "p4", "-cq", "20", "-pix_fmt", "yuv420p"],
    )
    monkeypatch.setattr(
        video_encoder,
        "get_gpu_capability",
        _fake_capability(NO_NVENC_CAPABILITY),
    )
    assert get_encoder(quality="20") == (
        "libx264",
        ["-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"],
    )


# ── validate_output fixtures (real ffmpeg) ────────────────────────────

def _make_video(path: Path, *, duration: float, size: str,
                with_audio: bool = True) -> Path:
    cmd = [
        "ffmpeg", "-y", "-f", "lavfi",
        "-i", f"color=c=0xE8E8E8:s={size}:r=30:d={duration}",
    ]
    if with_audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}"]
    cmd += [
        "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
    ]
    if with_audio:
        cmd += ["-c:a", "aac", "-shortest"]
    cmd += [str(path)]
    subprocess.run(
        cmd, check=True, timeout=60,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return path


def test_validate_output_passes_good_file(tmp_path):
    good = _make_video(
        tmp_path / "good.mp4", duration=6.0, size="1080x1920"
    )
    result = validate_output(good, expected_duration_s=6.0)
    assert result["ok"] is True, result
    assert result["reason"] == "ok"
    assert result["details"]["width"] == 1080
    assert result["details"]["height"] == 1920
    assert result["details"]["has_audio"] is True


def test_validate_output_passes_without_planned_duration(tmp_path):
    good = _make_video(
        tmp_path / "good.mp4", duration=6.0, size="1080x1920"
    )
    assert validate_output(good)["ok"] is True


def test_validate_output_passes_duration_within_tolerance(tmp_path):
    # 5.8s vs 6.0s planned: inside ±0.5s.
    good = _make_video(
        tmp_path / "good.mp4", duration=5.8, size="1080x1920"
    )
    assert validate_output(good, expected_duration_s=6.0)["ok"] is True


def test_validate_output_fails_wrong_size_with_named_reason(tmp_path):
    wrong = _make_video(
        tmp_path / "wrong.mp4", duration=6.0, size="1280x720"
    )
    result = validate_output(wrong, expected_duration_s=6.0)
    assert result["ok"] is False
    assert "wrong resolution 1280x720" in result["reason"], result
    assert "1080x1920" in result["reason"]


def test_validate_output_fails_silent_file_with_named_reason(tmp_path):
    silent = _make_video(
        tmp_path / "silent.mp4", duration=6.0, size="1080x1920",
        with_audio=False,
    )
    result = validate_output(silent, expected_duration_s=6.0)
    assert result["ok"] is False
    assert result["reason"] == "no audio stream in output", result


def test_validate_output_fails_short_file_with_named_reason(tmp_path):
    short = _make_video(
        tmp_path / "short.mp4", duration=3.0, size="1080x1920"
    )
    result = validate_output(short, expected_duration_s=6.0)
    assert result["ok"] is False
    assert "differs from planned 6.00s" in result["reason"], result
    assert "3.00s" in result["reason"]


def test_duration_tolerance_is_1_5s():
    # User decision Dec 5: the validation bar is ±1.5s — one number
    # shared by validation and the normalize window.
    from utils.video_encoder import (
        DEFAULT_DURATION_TOLERANCE_S,
        MAX_DURATION_NORMALIZE_S,
    )

    assert DEFAULT_DURATION_TOLERANCE_S == 1.5
    assert MAX_DURATION_NORMALIZE_S == 1.5


def test_validate_output_passes_subsecond_drift(tmp_path):
    # L2: 30.72s assembled vs 30.02s planned (0.70s drift) must pass —
    # duration validation is a gross-mismatch guard only (±1.5s).
    good = _make_video(
        tmp_path / "drift.mp4", duration=6.7, size="1080x1920"
    )
    result = validate_output(good, expected_duration_s=6.0)
    assert result["ok"] is True, result


def test_validate_output_passes_just_inside_tolerance(tmp_path):
    # 4.65s vs 6.0s planned: 1.35s drift, just inside the ±1.5s bar.
    good = _make_video(
        tmp_path / "inside.mp4", duration=4.65, size="1080x1920"
    )
    result = validate_output(good, expected_duration_s=6.0)
    assert result["ok"] is True, result


def test_validate_output_fails_just_outside_tolerance(tmp_path):
    # 4.35s vs 6.0s planned: 1.65s out, just past the ±1.5s bar (the
    # bar moved from ±0.5s — a 0.6s drift no longer fails).
    short = _make_video(
        tmp_path / "edge.mp4", duration=4.35, size="1080x1920"
    )
    result = validate_output(short, expected_duration_s=6.0)
    assert result["ok"] is False
    assert "differs from planned" in result["reason"], result


def test_validate_output_fails_missing_file(tmp_path):
    result = validate_output(tmp_path / "does-not-exist.mp4", 6.0)
    assert result["ok"] is False
    assert "missing" in result["reason"], result


# ── normalize_output_duration (L2 fix) ────────────────────────────────

def _probe_duration(path: Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, timeout=30,
    )
    return float(out.stdout.strip() or 0.0)


def test_normalize_trims_overlong_file(tmp_path):
    # L2 case, scaled: 6.70s vs 6.00s planned — stream-copy trim to plan.
    over = _make_video(tmp_path / "over.mp4", duration=6.7, size="1080x1920")
    result = normalize_output_duration(over, 6.0)
    assert result["adjusted"] is True, result
    assert abs(_probe_duration(over) - 6.0) <= 0.5, result
    assert validate_output(over, expected_duration_s=6.0)["ok"] is True


def test_normalize_never_pads_short_file(tmp_path):
    # 5.30s vs 6.00s planned — padding clones the last frame over
    # silence, which QA T3/T5 fail (live Dec 11, 2026). Under-plan
    # files stay untouched; validation tolerance judges them.
    short = _make_video(tmp_path / "short.mp4", duration=5.3, size="1080x1920")
    before = short.stat().st_mtime_ns
    result = normalize_output_duration(short, 6.0)
    assert result["adjusted"] is False, result
    assert "no pad tail" in result["reason"]
    assert short.stat().st_mtime_ns == before


def test_normalize_noop_within_threshold(tmp_path):
    # 6.02s vs 6.00s: inside 0.05s — file untouched.
    good = _make_video(tmp_path / "good.mp4", duration=6.02, size="1080x1920")
    before = good.stat().st_mtime_ns
    result = normalize_output_duration(good, 6.0)
    assert result["adjusted"] is False, result
    assert good.stat().st_mtime_ns == before
    assert abs(_probe_duration(good) - 6.02) <= 0.05


def test_normalize_trims_drift_just_inside_window(tmp_path):
    # 7.35s vs 6.00s: 1.35s drift, just inside the ±1.5s window —
    # stream-copy trim to plan.
    over = _make_video(tmp_path / "over135.mp4", duration=7.35, size="1080x1920")
    result = normalize_output_duration(over, 6.0)
    assert result["adjusted"] is True, result
    assert abs(_probe_duration(over) - 6.0) <= 0.5, result
    assert validate_output(over, expected_duration_s=6.0)["ok"] is True


def test_normalize_leaves_drift_just_outside_window_untouched(tmp_path):
    # 7.65s vs 6.00s: 1.65s drift, just outside the ±1.5s window —
    # left as-is so validate_output can fail it visibly.
    long = _make_video(tmp_path / "long165.mp4", duration=7.65, size="1080x1920")
    result = normalize_output_duration(long, 6.0)
    assert result["adjusted"] is False, result
    assert abs(_probe_duration(long) - 7.65) <= 0.1
    assert validate_output(long, expected_duration_s=6.0)["ok"] is False


def test_normalize_leaves_gross_drift_untouched(tmp_path):
    # 9.00s vs 6.00s: 3.0s drift exceeds the ±1.5s normalize window —
    # left as-is so validate_output can fail it visibly.
    long = _make_video(tmp_path / "long.mp4", duration=9.0, size="1080x1920")
    result = normalize_output_duration(long, 6.0)
    assert result["adjusted"] is False, result
    assert abs(_probe_duration(long) - 9.0) <= 0.1
    assert validate_output(long, expected_duration_s=6.0)["ok"] is False


def test_normalize_missing_file_never_raises(tmp_path):
    result = normalize_output_duration(tmp_path / "nope.mp4", 6.0)
    assert result["adjusted"] is False
    assert "could not be probed" in result["reason"] or "missing" in result["reason"]


# ── Assembly uses get_encoder() ───────────────────────────────────────

from utils import video_pipeline  # noqa: E402
from utils.video_pipeline import (  # noqa: E402
    ScenePlan,
    _image_to_mp4,
    assemble_video,
    assemble_video_ffmpeg,
)

NVENC_ARGS = ("h264_nvenc", ["-preset", "p4", "-cq", "23", "-pix_fmt", "yuv420p"])


def _make_scene_clip(path: Path, duration: float = 6.0) -> Path:
    return _make_video(path, duration=duration, size="1080x1920")


def _make_scene(idx: int, start: float, end: float, clip: Path) -> ScenePlan:
    return ScenePlan(
        idx=idx,
        start=start,
        end=end,
        part="body",
        source_text="test narration",
        subtitle="TEST",
        visual_description="test scene",
        keywords=["test"],
        energy="calm",
        clip_path=str(clip),
    )


def _make_audio_fixture(path: Path, duration: float = 6.0) -> Path:
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi",
            "-i", f"sine=frequency=440:duration={duration}",
            "-ar", "44100", "-ac", "2", str(path),
        ],
        check=True, timeout=60,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return path


def _probe(path: Path) -> dict:
    out = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "stream=codec_type,width,height",
            "-show_entries", "format=duration",
            "-of", "json", str(path),
        ],
        check=True, capture_output=True, text=True, timeout=30,
    )
    return json.loads(out.stdout)


def test_assemble_ffmpeg_builds_nvenc_command(monkeypatch, tmp_path):
    """Mocked NVENC selection -> the ffmpeg command carries
    h264_nvenc + p4/cq (and no libx264/crf). The encode itself is
    faked here (subprocess mocked); the real-encode behaviour is
    covered by the fallback test below."""
    clip = _make_scene_clip(tmp_path / "clip.mp4")
    audio = _make_audio_fixture(tmp_path / "audio.mp3")
    scenes = [_make_scene(0, 0.0, 3.0, clip), _make_scene(1, 3.0, 6.0, clip)]
    calls: list[list] = []

    def _fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return MagicMock(returncode=0)

    monkeypatch.setattr(
        video_pipeline, "get_encoder", lambda quality=None: NVENC_ARGS
    )
    monkeypatch.setattr(video_pipeline, "_ffprobe_duration", lambda p: 6.0)
    with patch("subprocess.run", side_effect=_fake_run):
        result = assemble_video_ffmpeg(
            scenes, run_id=f"gate4-cmd-{uuid.uuid4().hex[:8]}",
            audio_path=str(audio),
        )
    encode_cmds = [c for c in calls if "-filter_complex" in c]
    assert len(encode_cmds) == 1, calls
    cmd = encode_cmds[0]
    assert "-c:v" in cmd and "h264_nvenc" in cmd, cmd
    assert "-preset" in cmd and "p4" in cmd, cmd
    assert "-cq" in cmd and "23" in cmd, cmd
    assert "-crf" not in cmd and "libx264" not in cmd, cmd
    assert result["video_path"].endswith(".mp4")


def test_assemble_with_mocked_nvenc_produces_valid_mp4_via_fallback(
    monkeypatch, tmp_path, capsys
):
    """Mocked NVENC selection, REAL ffmpeg: this VM has no NVIDIA
    driver, so the NVENC attempt fails for real and the existing
    MoviePy/libx264 fallback must still produce a valid MP4. The
    test asserts the fallback (assembler == 'moviepy') — it never
    claims an NVENC encode happened."""
    clip = _make_scene_clip(tmp_path / "clip.mp4")
    audio = _make_audio_fixture(tmp_path / "audio.mp3")
    scenes = [_make_scene(0, 0.0, 3.0, clip), _make_scene(1, 3.0, 6.0, clip)]
    run_id = f"gate4-fallback-{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(
        video_pipeline, "get_encoder", lambda quality=None: NVENC_ARGS
    )
    result = assemble_video(
        scenes, run_id=run_id, audio_path=str(audio)
    )
    video_path = Path(result["video_path"])
    try:
        # The MoviePy fallback result carries no "assembler" key —
        # only the ffmpeg fast path returns assembler="ffmpeg".
        # So "not ffmpeg" + a valid file + the fast-path-failed log
        # line is the honest fallback signal.
        assert result.get("assembler") != "ffmpeg", result
        assert video_path.exists()
        probe = _probe(video_path)
        video_stream = next(
            s for s in probe["streams"] if s["codec_type"] == "video"
        )
        assert (video_stream["width"], video_stream["height"]) == (1080, 1920)
        assert any(
            s["codec_type"] == "audio" for s in probe["streams"]
        )
        assert float(probe["format"]["duration"]) == pytest.approx(6.0, abs=0.5)
        captured = capsys.readouterr()
        assert "ffmpeg fast-path failed" in captured.out, captured.out
    finally:
        base = BACKEND_DIR / "generated_videos"
        for p in base.glob(f"*{run_id}*"):
            try:
                p.unlink()
            except OSError:
                pass


def test_image_to_mp4_with_mocked_nvenc_still_produces_valid_mp4(
    monkeypatch, tmp_path
):
    """Plate path with mocked NVENC selection: on this VM the ffmpeg
    NVENC attempt fails and the MoviePy fallback produces the file;
    on a real GPU the ffmpeg attempt succeeds. Either way the
    output is a valid 1080x1920 MP4."""
    from PIL import Image

    png = tmp_path / "plate.png"
    Image.new("RGB", (1080, 1920), (232, 232, 232)).save(png)
    out = tmp_path / "plate.mp4"
    monkeypatch.setattr(
        video_pipeline, "get_encoder", lambda quality=None: NVENC_ARGS
    )
    result = _image_to_mp4(png, out, duration=2.0)
    assert out.exists()
    probe = _probe(out)
    video_stream = next(
        s for s in probe["streams"] if s["codec_type"] == "video"
    )
    assert (video_stream["width"], video_stream["height"]) == (1080, 1920)
    assert set(result) == {"ffmpeg_success", "fallback_used"}


def test_image_to_mp4_unmocked_still_uses_libx264_on_this_vm(tmp_path):
    """Unmocked sanity: the real probe on this VM selects libx264,
    so the ffmpeg plate path succeeds directly (no fallback)."""
    from PIL import Image

    png = tmp_path / "plate.png"
    Image.new("RGB", (1080, 1920), (232, 232, 232)).save(png)
    out = tmp_path / "plate.mp4"
    result = _image_to_mp4(png, out, duration=2.0)
    assert result == {"ffmpeg_success": True, "fallback_used": False}, result
    assert out.exists()


# ── Worker wiring: a validation failure marks the plan failed ──────

from database import Base  # noqa: E402
from models import (  # noqa: E402
    BatchJob,
    Generation,
    ShotPlan,
    ShotScene,
    User,
)
from utils import render_guard, shot_plan_render  # noqa: E402


@pytest.fixture
def _worker_db(tmp_path):
    """Scratch SQLite DB with an owner user (same shape as the
    Gate 6 render tests, trimmed to what this gate needs)."""
    db_path = tmp_path / "gate4_render.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    session_factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def _setup():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_factory() as session:
            owner = User(
                email="krishna.dhakal03@gmail.com",
                password_hash="hash",
                plan="pro",
            )
            session.add(owner)
            await session.commit()
            await session.refresh(owner)
            return owner.id

    owner_id = asyncio.run(_setup())
    yield session_factory, owner_id
    asyncio.run(engine.dispose())


@pytest.fixture(autouse=True)
def _reset_render_guard_for_gate4(monkeypatch):
    monkeypatch.setenv("MAX_CONCURRENT_VIDEO_RENDERS", "1")
    render_guard.reset_render_guard_for_tests()
    yield
    render_guard.reset_render_guard_for_tests()


def _seed_worker_plan(session_factory, owner_id, plan_id, clip):
    batch_id = f"batch_{uuid.uuid4().hex[:12]}"

    async def _run():
        async with session_factory() as session:
            session.add(
                BatchJob(
                    id=batch_id, user_id=owner_id, total_videos=1,
                    status="queued",
                )
            )
            generation = Generation(
                user_id=owner_id, input_type="text",
                input_content="chair-stand test", topic="chair-stand test",
                status="processing", batch_id=batch_id,
            )
            session.add(generation)
            await session.flush()
            session.add(
                ShotPlan(
                    id=plan_id, generation_id=generation.id,
                    user_id=owner_id, topic="chair-stand test",
                    format="bodytruth-test", status="approved",
                    planned_duration_s=6.0,
                )
            )
            await session.flush()
            for spec in [
                {
                    "idx": 0, "start_s": 0.0, "end_s": 3.0,
                    "part": "hook",
                    "narration_text": "Can you pass the chair-stand test?",
                    "on_screen_text": "CAN YOU PASS?",
                    "asset_source": "stock", "asset_ref": str(clip),
                    "asset_status": "matched",
                },
                {
                    "idx": 1, "start_s": 3.0, "end_s": 6.0,
                    "part": "cta",
                    "narration_text": "Try it now and tell us your count.",
                    "on_screen_text": "YOUR TURN",
                    "asset_source": "motion-plate", "asset_ref": None,
                    "asset_status": "fallback-approved",
                    "fallback_reason": "no stock clip matched",
                },
            ]:
                session.add(
                    ShotScene(
                        shot_plan_id=plan_id,
                        idx=spec["idx"],
                        start_s=spec["start_s"], end_s=spec["end_s"],
                        part=spec["part"],
                        narration_text=spec["narration_text"],
                        on_screen_text=spec["on_screen_text"],
                        visual_description="test scene",
                        keywords=json.dumps(["chair", "stand"]),
                        energy="calm",
                        asset_source=spec["asset_source"],
                        asset_ref=spec["asset_ref"],
                        asset_status=spec["asset_status"],
                        fallback_reason=spec.get("fallback_reason"),
                        visual_score=8,
                        credits_cost=0.0,
                    )
                )
            await session.commit()
            return batch_id, generation.id

    return asyncio.run(_run())


def _worker_plan_row(session_factory, plan_id):
    async def _run():
        async with session_factory() as session:
            return (
                await session.execute(
                    select(ShotPlan).where(ShotPlan.id == plan_id)
                )
            ).scalars().all()[0]

    return asyncio.run(_run())


def test_worker_marks_plan_failed_when_validation_fails(
    _worker_db, tmp_path
):
    """Assembly succeeds, validation fails (mocked ffprobe reason)
    -> the plan is marked failed with that reason on
    ShotPlan.error_message, and the video is never marked done."""
    session_factory, owner_id = _worker_db
    clip = _make_scene_clip(tmp_path / "clip.mp4")
    audio = _make_audio_fixture(tmp_path / "audio.mp3")
    plan_id = f"plan-{uuid.uuid4().hex[:8]}"
    _seed_worker_plan(session_factory, owner_id, plan_id, clip)
    generated = BACKEND_DIR / "generated_videos"
    before = (
        {str(p) for p in generated.rglob("*")} if generated.exists() else set()
    )
    tts = MagicMock(
        return_value=SimpleNamespace(
            audio_file=str(audio), provider="fixture", audio_url=""
        )
    )
    try:
        with (
            patch.object(shot_plan_render, "generate_voice", tts),
            patch.object(
                shot_plan_render,
                "validate_output",
                return_value={
                    "ok": False,
                    "reason": (
                        "wrong resolution 1280x720, expected 1080x1920"
                    ),
                    "details": {},
                },
            ),
        ):
            result = asyncio.run(
                shot_plan_render.run_shot_plan_render(
                    plan_id, owner_id, session_factory=session_factory
                )
            )
        assert result["status"] == "failed", result
        assert "wrong resolution" in result["error"], result
        plan = _worker_plan_row(session_factory, plan_id)
        assert plan.status == "failed"
        assert plan.error_message is not None
        assert "wrong resolution 1280x720" in plan.error_message
    finally:
        if generated.exists():
            for p in generated.rglob("*"):
                if str(p) not in before and p.is_file():
                    try:
                        p.unlink()
                    except OSError:
                        pass


# ── #163: proportional T2 tolerance ─────────────────────────────────────────

def _fake_probe(duration):
    return {
        "streams": [
            {"codec_type": "video", "width": 1080, "height": 1920},
            {"codec_type": "audio"},
        ],
        "format": {"duration": str(duration)},
    }


def test_tolerance_is_max_of_floor_and_ten_percent():
    from utils.video_encoder import duration_tolerance_s

    assert duration_tolerance_s(6.0) == 1.5  # short plan keeps the floor
    assert duration_tolerance_s(31.54) == pytest.approx(3.154)


def test_validate_output_gtts_pace_drift_passes_gross_fails(tmp_path, monkeypatch):
    import utils.video_encoder as ve

    f = tmp_path / "v.mp4"
    f.write_bytes(b"x")
    monkeypatch.setattr(ve, "_ffprobe_json", lambda p: _fake_probe(33.98))
    assert ve.validate_output(f, 31.54)["ok"] is True
    monkeypatch.setattr(ve, "_ffprobe_json", lambda p: _fake_probe(31.54 * 1.5))
    result = ve.validate_output(f, 31.54)
    assert result["ok"] is False
    assert "tolerance ±3.15s" in result["reason"]
    # Short plan: 1.5s floor still applies.
    monkeypatch.setattr(ve, "_ffprobe_json", lambda p: _fake_probe(7.7))
    assert ve.validate_output(f, 6.0)["ok"] is False


def test_quality_t2_uses_shared_proportional_tolerance(tmp_path, monkeypatch):
    import utils.quality_evaluator as qe
    import utils.video_encoder as ve

    f = tmp_path / "v.mp4"
    f.write_bytes(b"x")
    monkeypatch.setattr(ve, "_ffprobe_json", lambda p: _fake_probe(33.98))
    _t1, t2 = qe._check_t1_t2(str(f), 31.54, _fake_probe(33.98))
    assert t2["status"] == "pass"
    assert "±3.15s" in t2["detail"]
    monkeypatch.setattr(ve, "_ffprobe_json", lambda p: _fake_probe(47.31))
    _t1, t2 = qe._check_t1_t2(str(f), 31.54, _fake_probe(47.31))
    assert t2["status"] == "fail"
