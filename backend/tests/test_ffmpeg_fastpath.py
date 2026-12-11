"""Regression tests: ffmpeg fast-path argument order + stderr surfacing."""
import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from utils import video_pipeline as vp
from utils.video_pipeline import ScenePlan

HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
needs_ffmpeg = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg/ffprobe not available")


def _scene(idx, start, end, clip):
    return ScenePlan(idx=idx, start=start, end=end, part="hook",
                     source_text="Hello", subtitle="Hello",
                     visual_description="", keywords=[], energy="high",
                     clip_path=str(clip))


def _make_clip(path):
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=30",
         "-pix_fmt", "yuv420p", str(path)],
        check=True, capture_output=True, timeout=60)


def _make_audio(path):
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=3", str(path)],
        check=True, capture_output=True, timeout=60)


@needs_ffmpeg
def test_fastpath_real_render_has_audio(tmp_path, monkeypatch):
    monkeypatch.setenv("VIDEO_FFMPEG_CRF", "30")
    clips = []
    for i in range(2):
        c = tmp_path / f"c{i}.mp4"
        _make_clip(c)
        clips.append(c)
    audio = tmp_path / "a.wav"
    _make_audio(audio)
    scenes = [_scene(0, 0.0, 1.5, clips[0]), _scene(1, 1.5, 3.0, clips[1])]

    with patch.object(vp, "ASSETS_DIR", tmp_path), patch.object(vp, "TEMP_DIR", tmp_path):
        result = vp.assemble_video_ffmpeg(scenes, "fp_real", audio_path=str(audio))

    assert result["assembler"] == "ffmpeg"
    out = Path(result["video_path"])
    assert out.exists() and out.stat().st_size > 0
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type",
         "-of", "json", str(out)],
        capture_output=True, text=True, check=True, timeout=30)
    types = [s["codec_type"] for s in json.loads(probe.stdout)["streams"]]
    assert "video" in types and "audio" in types


def _fake_env(tmp_path):
    clip = tmp_path / "c.mp4"
    clip.write_bytes(b"x")
    audio = tmp_path / "a.wav"
    audio.write_bytes(b"x")
    return clip, audio


def test_fastpath_failure_surfaces_stderr(tmp_path, monkeypatch):
    clip, audio = _fake_env(tmp_path)
    monkeypatch.delenv("ALLOW_RENDER_WITHOUT_CAPTIONS", raising=False)
    stderr = "\n".join(f"line{i}" for i in range(40)) + "\nBOOM-unique-reason"

    def fake_run(cmd, **kw):
        raise subprocess.CalledProcessError(234, cmd, stderr=stderr)

    with patch.object(vp, "ASSETS_DIR", tmp_path), patch.object(vp, "TEMP_DIR", tmp_path), \
         patch.object(vp, "_ffprobe_duration", return_value=5.0), \
         patch.object(vp, "_write_ass"), \
         patch("subprocess.run", side_effect=fake_run):
        with pytest.raises(RuntimeError) as ei:
            vp.assemble_video_ffmpeg([_scene(0, 0, 2, clip)], "fp_fail", audio_path=str(audio))
    msg = str(ei.value)
    assert "BOOM-unique-reason" in msg
    assert "line40" not in msg and "line19" not in msg  # only the tail (last 20 lines)
    assert "line39" in msg


def test_fastpath_command_inputs_before_outputs(tmp_path, monkeypatch):
    clip, audio = _fake_env(tmp_path)
    captured = {}

    def fake_run(cmd, **kw):
        captured.setdefault("cmd", cmd)
        return subprocess.CompletedProcess(cmd, 0, stderr="")

    with patch.object(vp, "ASSETS_DIR", tmp_path), patch.object(vp, "TEMP_DIR", tmp_path), \
         patch.object(vp, "_ffprobe_duration", return_value=5.0), \
         patch.object(vp, "_write_ass"), \
         patch("subprocess.run", side_effect=fake_run):
        vp.assemble_video_ffmpeg([_scene(0, 0, 2, clip)], "fp_shape", audio_path=str(audio))

    cmd = captured["cmd"]
    last_input = max(i for i, a in enumerate(cmd) if a == "-i")
    assert cmd[last_input + 1] == str(audio)
    assert last_input < cmd.index("-filter_complex") < cmd.index("-map")
    assert "1:a" in cmd
