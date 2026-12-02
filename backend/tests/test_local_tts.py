"""Gate 7 — Kokoro TTS tier (Phase 3).

Covers ``backend/utils/local_tts.py`` (the wrapper, mocked pipeline
— kokoro/torch are NOT installed on this VM and no real synthesis
happens here), the Kokoro calibration constants (UNMEASURED
placeholders only — never hand-edited numbers), the Kokoro run of
``scripts/calibrate_tts.py`` (rewrites ONLY the Kokoro block), and
the ``routes/voice_gen.py`` provider order + cache read (mocked
Kokoro + mocked Edge TTS).

What is NOT proven here (laptop-only): real Kokoro audio, the
blind comparison, synth time / RAM, Kokoro's measured WPM, and
whether KPipeline picks the local weights file up (see the
local-file note in ``utils/local_tts.py``).
"""
from __future__ import annotations

import hashlib
import os
import sys
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault("ENCRYPTION_KEY", "oVh1jVPegT55NXD44C49ygRAInnGDy4N6jFDMUC68_o=")

from utils.local_tts import (  # noqa: E402
    COMPARISON_SCRIPT,
    GATE7_COMPARISON,
    KOKORO_VOICES,
    comparison_result,
)
from utils.model_registry import ModelNotInstalledError, ModelRecord  # noqa: E402

TEXT = "Can you stand up from a chair ten times?"


# ── Fakes ────────────────────────────────────────────────────────────────


def fake_registry(*, adopted: bool = False, installed: bool = False):
    """A registry whose kokoro-82m record has the given flags."""
    record = ModelRecord(
        id="kokoro-82m",
        version="hexgrad/Kokoro-82M",
        download_command=(
            "huggingface-cli download hexgrad/Kokoro-82M kokoro-v1_0.pth "
            "--local-dir C:\\AI\\models\\kokoro"
        ),
        adopted=adopted,
        installed=installed,
    )

    class _FakeRegistry:
        def get_model(self, model_id):
            return record if model_id == "kokoro-82m" else None

        def require_model(self, model_id):
            if model_id != "kokoro-82m":
                raise ModelNotInstalledError(f"unknown model {model_id!r}")
            if not record.installed:
                raise ModelNotInstalledError(
                    f"model {model_id} is not installed locally "
                    f"(file missing: C:\\AI\\models\\kokoro\\kokoro-v1_0.pth). "
                    f"Approved download (needs explicit approval, 327 MB): "
                    f"{record.download_command}"
                )
            return record

    return _FakeRegistry()


def patch_registry(monkeypatch, **flags):
    monkeypatch.setattr(
        "utils.model_registry.get_registry",
        lambda *args, **kwargs: fake_registry(**flags),
    )


def fake_pipeline(calls, *, audio_seconds: float = 1.0, chunks: int = 1):
    """A KPipeline stand-in yielding silent 24 kHz audio."""
    samples = int(24000 * audio_seconds)
    per_chunk = max(1, samples // chunks)

    def pipeline(text, voice="af_heart", speed=1.0, split_pattern=r"\n+"):
        calls.append({"text": text, "voice": voice, "speed": speed})
        for _ in range(chunks):
            yield "", "", np.zeros(per_chunk, dtype=np.float32)

    return pipeline


def fake_kokoro_synthesize(calls):
    """A local_tts.synthesize_kokoro stand-in writing a 4 KB wav."""
    def synthesize(text, out_path, voice=None, **_kwargs):
        calls.append({"text": text, "voice": voice})
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        Path(out_path).write_bytes(b"0" * 4096)
        return {
            "audio_file": str(out_path),
            "provider": "kokoro",
            "voice": voice or "af_heart",
            "duration_s": 1.0,
            "sample_rate": 24000,
            "synth_time_s": 0.1,
        }

    return synthesize


def fake_edge_tts(calls):
    """An edge_tts.generate_edge_tts_sync stand-in writing an mp3."""
    def generate(text, out_path, voice=None):
        calls.append({"text": text, "voice": voice})
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        Path(out_path).write_bytes(b"mp3" * 700)
        return out_path

    return generate


@pytest.fixture(autouse=True)
def _voice_tmp(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("VOICE_POSTPROCESS", "0")
    monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
    monkeypatch.delenv("KOKORO_ENABLED", raising=False)
    monkeypatch.delenv("KOKORO_VOICE", raising=False)
    monkeypatch.setattr(
        "subprocess.run",
        lambda cmd, **_kw: (
            Path(cmd[-1]).write_bytes(b"0" * 4096),
            MagicMock(returncode=0),
        )[1],
    )


def _generate(monkeypatch, text=TEXT, **request_kwargs):
    from routes.voice_gen import VoiceGenRequest, generate_voice

    return generate_voice(
        VoiceGenRequest(text=text, force_free=True, **request_kwargs)
    )


# ── Wrapper: lazy load, fixture, package decision ────────────────────────


def test_module_imports_without_kokoro_or_torch():
    assert "kokoro" not in sys.modules
    assert "torch" not in sys.modules
    import utils.local_tts  # noqa: F401

    assert "kokoro" not in sys.modules
    assert "torch" not in sys.modules


def test_comparison_script_is_exactly_300_chars():
    assert len(COMPARISON_SCRIPT) == 300
    assert len(COMPARISON_SCRIPT.split()) == 56
    assert GATE7_COMPARISON["script"] == COMPARISON_SCRIPT
    assert GATE7_COMPARISON["script_chars"] == 300
    assert GATE7_COMPARISON["script_words"] == 56


def test_comparison_fixture_is_pending():
    assert GATE7_COMPARISON["decision"] == "PENDING"
    takes = GATE7_COMPARISON["takes"]
    assert [(t["provider"], t["voice"]) for t in takes] == [
        ("edge_tts", "en-US-GuyNeural"),
        ("kokoro", "af_heart"),
        ("kokoro", "am_adam"),
    ]
    for take in takes:
        assert take["scores"] is None
        assert take["total"] is None
        assert take["audio_file"] is None
    assert GATE7_COMPARISON["blind_order"] is None
    assert GATE7_COMPARISON["user_pick"] is None
    assert GATE7_COMPARISON["synth"] is None
    assert GATE7_COMPARISON["phone"] is None
    assert GATE7_COMPARISON["date"] is None
    assert GATE7_COMPARISON["decided_by"] is None
    # The protocol is the plan's, verbatim in substance.
    assert "ties or beats Edge on total AND the user picks it blind" in (
        GATE7_COMPARISON["protocol"]
    )
    # A read never mutates the constant.
    assert comparison_result() == GATE7_COMPARISON
    assert comparison_result() is not GATE7_COMPARISON


def test_package_decision_kokoro_not_onnx():
    """The in-gate decision is kokoro (torch-based), pinned in
    requirements-gpu.txt — kokoro-onnx is not a dependency."""
    text = (BACKEND_DIR / "requirements-gpu.txt").read_text(encoding="utf-8")
    assert "kokoro==0.9.4" in text
    assert "kokoro-onnx" not in text


def test_kokoro_voices_are_the_downloaded_three():
    assert KOKORO_VOICES == ("af_heart", "am_adam", "af_bella")


# ── Adoption flag: env AND registry AND installed ────────────────────────


def test_kokoro_enabled_env_default_off(monkeypatch):
    from utils.local_tts import kokoro_enabled, kokoro_voice

    monkeypatch.delenv("KOKORO_ENABLED", raising=False)
    assert kokoro_enabled() is False
    monkeypatch.setenv("KOKORO_ENABLED", "1")
    assert kokoro_enabled() is True
    monkeypatch.setenv("KOKORO_ENABLED", "0")
    assert kokoro_enabled() is False
    monkeypatch.delenv("KOKORO_VOICE", raising=False)
    assert kokoro_voice() == "af_heart"
    monkeypatch.setenv("KOKORO_VOICE", "am_adam")
    assert kokoro_voice() == "am_adam"


@pytest.mark.parametrize(
    "env_on,adopted,installed,expected",
    [
        ("0", True, True, False),  # flag off: never attempted
        ("1", False, True, False),  # not adopted: never attempted
        ("1", True, False, False),  # adopted but file missing: refused
        ("1", True, True, True),  # all three keys turn: available
    ],
)
def test_kokoro_available_needs_all_three(monkeypatch, env_on, adopted, installed, expected):
    from utils.local_tts import kokoro_available

    monkeypatch.setenv("KOKORO_ENABLED", env_on)
    patch_registry(monkeypatch, adopted=adopted, installed=installed)
    assert kokoro_available() is expected


def test_require_model_refuses_naming_download_command(monkeypatch):
    from utils.local_tts import DOWNLOAD_COMMAND, require_model

    patch_registry(monkeypatch, adopted=True, installed=False)
    with pytest.raises(ModelNotInstalledError) as exc:
        require_model()
    assert "kokoro-v1_0.pth" in str(exc.value)
    assert "hexgrad/Kokoro-82M" in str(exc.value)
    assert "327 MB" in str(exc.value)
    assert DOWNLOAD_COMMAND in str(exc.value)


def test_resolve_voice_accepts_only_chosen_three():
    from utils.local_tts import resolve_voice

    for voice in ("af_heart", "am_adam", "af_bella"):
        assert resolve_voice(voice) == voice
    assert resolve_voice(None) == "af_heart"
    with pytest.raises(ValueError) as exc:
        resolve_voice("af_sky")
    assert "af_heart" in str(exc.value)
    assert "am_adam" in str(exc.value)
    assert "af_bella" in str(exc.value)


# ── Synthesis (mocked pipeline — no kokoro, no torch, no model) ──────────


def test_synthesize_with_injected_pipeline_writes_wav(tmp_path):
    from utils.local_tts import synthesize_kokoro

    calls: list = []
    out = tmp_path / "kokoro_test.wav"
    result = synthesize_kokoro(
        TEXT, out, pipeline=fake_pipeline(calls, audio_seconds=1.0)
    )
    assert result["provider"] == "kokoro"
    assert result["voice"] == "af_heart"
    assert result["duration_s"] == 1.0
    assert result["sample_rate"] == 24000
    assert result["audio_file"] == str(out)
    assert out.exists() and out.stat().st_size > 1000
    with wave.open(str(out), "rb") as wav:
        assert wav.getframerate() == 24000
        assert wav.getnchannels() == 1
        assert wav.getnframes() == 24000
    assert calls[0]["voice"] == "af_heart"


def test_synthesize_measures_duration_from_audio_not_text(tmp_path):
    """A 2s audio chunk for a 7-word sentence measures 2.0s —
    duration comes from the WAV, never from the text."""
    from utils.local_tts import synthesize_kokoro

    out = tmp_path / "kokoro_long.wav"
    result = synthesize_kokoro(
        "Short text.",
        out,
        pipeline=fake_pipeline([], audio_seconds=2.0, chunks=2),
    )
    assert result["duration_s"] == 2.0


def test_synthesize_empty_text_raises(tmp_path):
    from utils.local_tts import synthesize_kokoro

    with pytest.raises(ValueError, match="non-empty text"):
        synthesize_kokoro("   ", tmp_path / "x.wav", pipeline=fake_pipeline([]))


def test_synthesize_no_pipeline_absent_model_refuses(monkeypatch, tmp_path):
    from utils.local_tts import synthesize_kokoro

    patch_registry(monkeypatch, adopted=True, installed=False)
    with pytest.raises(ModelNotInstalledError) as exc:
        synthesize_kokoro(TEXT, tmp_path / "x.wav")
    assert "kokoro-v1_0.pth" in str(exc.value)


def test_synthesize_no_audio_raises(tmp_path):
    from utils.local_tts import synthesize_kokoro

    def empty_pipeline(text, voice="af_heart", speed=1.0, split_pattern=r"\n+"):
        if False:
            yield None

    with pytest.raises(RuntimeError, match="no audio"):
        synthesize_kokoro(TEXT, tmp_path / "x.wav", pipeline=empty_pipeline)


def test_measure_wav_duration_seconds(tmp_path):
    from utils.local_tts import _write_wav, measure_wav_duration_seconds

    out = tmp_path / "measured.wav"
    total = _write_wav(
        [np.zeros(12000, dtype=np.float32), np.zeros(12000, dtype=np.float32)],
        out,
    )
    assert total == 24000
    assert measure_wav_duration_seconds(out) == 1.0


# ── Calibration constants: Kokoro UNMEASURED, Edge untouched ─────────────


def test_kokoro_constants_are_unmeasured_placeholders():
    from utils.tts_calibration import (
        KOKORO_CHARS_PER_SEC,
        KOKORO_MEASURED,
        KOKORO_MEASURED_AT,
        KOKORO_PROVENANCE,
        KOKORO_VERSION,
        KOKORO_VOICE,
        KOKORO_WORST_RESIDUAL_PCT,
        KOKORO_WPM_MEDIAN,
        get_kokoro_calibration,
    )

    assert KOKORO_MEASURED is False
    assert KOKORO_MEASURED_AT is None
    assert KOKORO_VERSION is None
    assert KOKORO_WORST_RESIDUAL_PCT is None
    assert KOKORO_VOICE == "af_heart"
    assert KOKORO_PROVENANCE.startswith("UNMEASURED")
    # Placeholders only — the same fallback derivation as Edge, flagged.
    assert KOKORO_WPM_MEDIAN == 157.89
    assert KOKORO_CHARS_PER_SEC == 14.58
    calib = get_kokoro_calibration()
    assert calib["measured"] is False
    assert calib["provenance"].startswith("UNMEASURED")
    assert calib["voice"] == "af_heart"


def test_edge_constants_untouched():
    from utils.tts_calibration import (
        CHARS_PER_SEC,
        MEASURED,
        VOICE,
        WPM_MEDIAN,
    )

    assert WPM_MEDIAN == 157.89
    assert CHARS_PER_SEC == 14.58
    assert VOICE == "en-US-GuyNeural"
    assert MEASURED is False


def test_estimate_seconds_provider_kokoro_selects_kokoro_set(monkeypatch):
    from utils import tts_calibration as tc

    monkeypatch.setattr(tc, "KOKORO_WPM_MEDIAN", 120.0)
    monkeypatch.setattr(tc, "KOKORO_CHARS_PER_SEC", 11.0)
    four_words = "one two three four"
    kokoro_est = tc.estimate_seconds(four_words, provider="kokoro")
    edge_est = tc.estimate_seconds(four_words, provider="edge")
    assert kokoro_est.seconds == 2.0  # 4 words at 120 WPM
    assert edge_est.seconds != kokoro_est.seconds
    # An explicit wpm still wins over both sets.
    assert tc.estimate_seconds(four_words, wpm=60.0).seconds == 4.0


def _fixture_result():
    from utils.tts_calibration import CORPUS, compute_calibration

    measurements = [
        {"text": s, "duration_s": 2.0} for s in CORPUS
    ]
    return compute_calibration(
        measurements,
        voice="af_heart",
        measured_at="2026-12-02",
        edge_tts_version="0.9.4",
    )


def test_kokoro_write_rewrites_only_kokoro_block(tmp_path, monkeypatch):
    import scripts.calibrate_tts as calib

    real_text = (BACKEND_DIR / "utils" / "tts_calibration.py").read_text(
        encoding="utf-8"
    )
    copy_path = tmp_path / "tts_calibration.py"
    copy_path.write_text(real_text, encoding="utf-8")
    monkeypatch.setattr(calib, "CONSTANTS_PATH", copy_path)

    calib.write_kokoro_constants(_fixture_result())

    rewritten = copy_path.read_text(encoding="utf-8")
    assert "KOKORO_MEASURED: bool = True" in rewritten
    assert 'KOKORO_VOICE: str = "af_heart"' in rewritten
    assert 'KOKORO_VERSION: str | None = "0.9.4"' in rewritten
    assert "kokoro 0.9.4" in rewritten
    # The Edge block is byte-identical.
    assert "WPM_MEDIAN: float = 157.89" in rewritten
    assert "MEASURED: bool = False" in rewritten
    before = real_text.split("# BEGIN KOKORO GENERATED CONSTANTS")[0]
    after = real_text.split("# END KOKORO GENERATED CONSTANTS")[1]
    assert rewritten.startswith(before)
    assert rewritten.endswith("# END KOKORO GENERATED CONSTANTS" + after)


def test_edge_write_leaves_kokoro_block_untouched(tmp_path, monkeypatch):
    import scripts.calibrate_tts as calib

    real_text = (BACKEND_DIR / "utils" / "tts_calibration.py").read_text(
        encoding="utf-8"
    )
    copy_path = tmp_path / "tts_calibration.py"
    copy_path.write_text(real_text, encoding="utf-8")
    monkeypatch.setattr(calib, "CONSTANTS_PATH", copy_path)

    calib.write_constants(_fixture_result())

    rewritten = copy_path.read_text(encoding="utf-8")
    assert "MEASURED: bool = True" in rewritten
    # The Kokoro block is byte-identical.
    kokoro_before = real_text.split("# BEGIN KOKORO GENERATED CONSTANTS")[1].split(
        "# END KOKORO GENERATED CONSTANTS"
    )[0]
    kokoro_after = rewritten.split("# BEGIN KOKORO GENERATED CONSTANTS")[1].split(
        "# END KOKORO GENERATED CONSTANTS"
    )[0]
    assert kokoro_after == kokoro_before
    assert "KOKORO_MEASURED: bool = False" in rewritten


def test_kokoro_write_refuses_without_markers(tmp_path, monkeypatch):
    import scripts.calibrate_tts as calib

    bad_path = tmp_path / "tts_calibration.py"
    bad_path.write_text("# no markers here\nKOKORO_WPM_MEDIAN = 1\n", encoding="utf-8")
    monkeypatch.setattr(calib, "CONSTANTS_PATH", bad_path)
    with pytest.raises(RuntimeError, match="markers not found"):
        calib.write_kokoro_constants(_fixture_result())


# ── voice_gen: provider order + cache ────────────────────────────────────


def test_kokoro_adopted_tried_before_edge(monkeypatch):
    import utils.local_tts as lt

    kokoro_calls: list = []
    edge_calls: list = []
    monkeypatch.setenv("KOKORO_ENABLED", "1")
    patch_registry(monkeypatch, adopted=True, installed=True)
    monkeypatch.setattr(
        lt, "synthesize_kokoro", fake_kokoro_synthesize(kokoro_calls)
    )
    monkeypatch.setattr(
        "utils.edge_tts.generate_edge_tts_sync", fake_edge_tts(edge_calls)
    )

    result = _generate(monkeypatch)

    assert result.provider == "kokoro"
    assert len(kokoro_calls) == 1
    assert edge_calls == []


def test_not_adopted_edge_first_kokoro_never_called(monkeypatch):
    import utils.local_tts as lt

    kokoro_calls: list = []
    edge_calls: list = []
    monkeypatch.setenv("KOKORO_ENABLED", "1")
    patch_registry(monkeypatch, adopted=False, installed=True)
    monkeypatch.setattr(
        lt, "synthesize_kokoro", fake_kokoro_synthesize(kokoro_calls)
    )
    monkeypatch.setattr(
        "utils.edge_tts.generate_edge_tts_sync", fake_edge_tts(edge_calls)
    )

    result = _generate(monkeypatch)

    assert result.provider == "edge_tts"
    assert kokoro_calls == []
    assert len(edge_calls) == 1


def test_flag_off_kokoro_never_attempted_even_when_installed(monkeypatch):
    import utils.local_tts as lt

    kokoro_calls: list = []
    edge_calls: list = []
    monkeypatch.setenv("KOKORO_ENABLED", "0")
    patch_registry(monkeypatch, adopted=True, installed=True)
    monkeypatch.setattr(
        lt, "synthesize_kokoro", fake_kokoro_synthesize(kokoro_calls)
    )
    monkeypatch.setattr(
        "utils.edge_tts.generate_edge_tts_sync", fake_edge_tts(edge_calls)
    )

    result = _generate(monkeypatch)

    assert result.provider == "edge_tts"
    assert kokoro_calls == []


def test_model_absent_falls_back_to_edge(monkeypatch):
    import utils.local_tts as lt

    kokoro_calls: list = []
    edge_calls: list = []
    monkeypatch.setenv("KOKORO_ENABLED", "1")
    patch_registry(monkeypatch, adopted=True, installed=False)
    monkeypatch.setattr(
        lt, "synthesize_kokoro", fake_kokoro_synthesize(kokoro_calls)
    )
    monkeypatch.setattr(
        "utils.edge_tts.generate_edge_tts_sync", fake_edge_tts(edge_calls)
    )

    result = _generate(monkeypatch)

    assert result.provider == "edge_tts"
    assert kokoro_calls == []
    assert len(edge_calls) == 1


def test_kokoro_failure_falls_through_to_edge(monkeypatch):
    import utils.local_tts as lt

    edge_calls: list = []
    monkeypatch.setenv("KOKORO_ENABLED", "1")
    patch_registry(monkeypatch, adopted=True, installed=True)
    monkeypatch.setattr(
        lt, "synthesize_kokoro", MagicMock(side_effect=RuntimeError("boom"))
    )
    monkeypatch.setattr(
        "utils.edge_tts.generate_edge_tts_sync", fake_edge_tts(edge_calls)
    )

    result = _generate(monkeypatch)

    assert result.provider == "edge_tts"
    assert len(edge_calls) == 1


def test_kokoro_cache_hit_second_request_no_synthesis(monkeypatch):
    import utils.local_tts as lt

    kokoro_calls: list = []
    monkeypatch.setenv("KOKORO_ENABLED", "1")
    patch_registry(monkeypatch, adopted=True, installed=True)
    monkeypatch.setattr(
        lt, "synthesize_kokoro", fake_kokoro_synthesize(kokoro_calls)
    )

    first = _generate(monkeypatch)
    second = _generate(monkeypatch)

    assert first.provider == "kokoro"
    assert second.provider == "kokoro"
    assert first.audio_file == second.audio_file
    assert len(kokoro_calls) == 1  # second request was a cache hit


def test_edge_cache_hit_second_request_no_synthesis(monkeypatch):
    edge_calls: list = []
    patch_registry(monkeypatch, adopted=False, installed=False)
    monkeypatch.setattr(
        "utils.edge_tts.generate_edge_tts_sync", fake_edge_tts(edge_calls)
    )

    first = _generate(monkeypatch)
    second = _generate(monkeypatch)

    assert first.provider == "edge_tts"
    assert second.provider == "edge_tts"
    assert first.audio_file == second.audio_file
    assert len(edge_calls) == 1  # second request was a cache hit


def test_cache_is_keyed_by_provider(monkeypatch):
    import utils.local_tts as lt

    kokoro_calls: list = []
    edge_calls: list = []
    monkeypatch.setenv("KOKORO_ENABLED", "1")
    patch_registry(monkeypatch, adopted=True, installed=True)
    monkeypatch.setattr(
        lt, "synthesize_kokoro", fake_kokoro_synthesize(kokoro_calls)
    )
    monkeypatch.setattr(
        "utils.edge_tts.generate_edge_tts_sync", fake_edge_tts(edge_calls)
    )

    kokoro_result = _generate(monkeypatch)
    # Same text, Kokoro now off the table — Edge must synthesize its
    # own file, not return the Kokoro file.
    patch_registry(monkeypatch, adopted=False, installed=False)
    edge_result = _generate(monkeypatch)

    assert kokoro_result.provider == "kokoro"
    assert edge_result.provider == "edge_tts"
    assert kokoro_result.audio_file != edge_result.audio_file
    assert len(kokoro_calls) == 1
    assert len(edge_calls) == 1


def test_cache_is_keyed_by_voice(monkeypatch):
    import utils.local_tts as lt

    kokoro_calls: list = []
    monkeypatch.setenv("KOKORO_ENABLED", "1")
    patch_registry(monkeypatch, adopted=True, installed=True)
    monkeypatch.setattr(
        lt, "synthesize_kokoro", fake_kokoro_synthesize(kokoro_calls)
    )

    heart = _generate(monkeypatch, kokoro_voice="af_heart")
    adam = _generate(monkeypatch, kokoro_voice="am_adam")
    heart_again = _generate(monkeypatch, kokoro_voice="af_heart")

    assert heart.audio_file != adam.audio_file
    assert heart_again.audio_file == heart.audio_file
    assert len(kokoro_calls) == 2  # af_heart once, am_adam once
    assert [c["voice"] for c in kokoro_calls] == ["af_heart", "am_adam"]


def test_small_cached_file_is_ignored(monkeypatch):
    import utils.local_tts as lt

    kokoro_calls: list = []
    monkeypatch.setenv("KOKORO_ENABLED", "1")
    patch_registry(monkeypatch, adopted=True, installed=True)
    monkeypatch.setattr(
        lt, "synthesize_kokoro", fake_kokoro_synthesize(kokoro_calls)
    )

    text_hash = hashlib.sha256(TEXT.encode("utf-8")).hexdigest()[:16]
    stale = Path(f"assets/voice_cache/voice_kokoro_af_heart_{text_hash}.wav")
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_bytes(b"stub")  # 4 bytes — not a usable cache entry

    result = _generate(monkeypatch)

    assert result.provider == "kokoro"
    assert len(kokoro_calls) == 1
    assert Path(result.audio_file).stat().st_size >= 1000


def test_per_scene_kokoro_voice_choice(monkeypatch):
    import utils.local_tts as lt

    kokoro_calls: list = []
    monkeypatch.setenv("KOKORO_ENABLED", "1")
    patch_registry(monkeypatch, adopted=True, installed=True)
    monkeypatch.setattr(
        lt, "synthesize_kokoro", fake_kokoro_synthesize(kokoro_calls)
    )

    result = _generate(monkeypatch, kokoro_voice="am_adam")

    assert result.provider == "kokoro"
    assert kokoro_calls[0]["voice"] == "am_adam"


def test_kokoro_costs_zero():
    from utils.cost import FREE_TTS_PROVIDERS, elevenlabs_chars_for

    assert "kokoro" in FREE_TTS_PROVIDERS
    assert elevenlabs_chars_for(
        text=TEXT, actual_provider="kokoro"
    ) == 0
