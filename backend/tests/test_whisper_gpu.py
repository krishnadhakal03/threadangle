"""Gate 3 — faster-whisper GPU tier (Phase 3).

Device resolution (mocked capability): CUDA -> "cuda" + "small" +
float16; no GPU -> "cpu" + "base" + int8; LOCAL_GPU_ENABLED=off ->
"cpu" even with a GPU present; FAST_WHISPER_MODEL still wins on
both paths. Word-timing parity: same fixture audio, CPU base vs
mocked-GPU small — word count and order identical, per-word starts
within 0.15 s, timings from the model, never estimated. Absent-model
refusal: the loader refuses naming the approved download command.

Mocking note (honest): the real ``base`` weights ARE in this VM's HF
cache and load offline, but the real ``small`` weights are NOT (only
tokenizer blobs, no model.bin — 2.6 MB). So the GPU/small side is a
mocked WhisperModel, and the base side is mocked too, so both sides
of the parity comparison run under identical conditions. The BASE
timing table below is NOT invented: it is the real faster-whisper
1.2.1 base/int8/CPU output for the first 10 words of the repo's
32.37 s Edge-TTS cache file
(``backend/assets/voice_cache/voice_free_5c6c65d89d62dc0f.wav``,
git-ignored cache, not a committed fixture), recorded Dec 2, 2026.
The SMALL table is the same word list with small independent
start/end deltas (<= 0.02 s) — a stand-in for the small model until
the laptop can run the real one. Real base-vs-small parity is a
laptop verification item (Gate 9), not claimed here.

No model is downloaded by any test in this file: the fake model
never touches the network, and the refusal tests assert the real
WhisperModel is never constructed when the weights are absent.
"""
from __future__ import annotations

import os
import sys
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault(
    "ENCRYPTION_KEY", "vCFWJC-V0zOgUtPquz3O33TOzSmZB7A-V4I5qHWEM8o="
)

from utils import caption_generator, gpu_capability  # noqa: E402

# Real faster-whisper 1.2.1 base/int8/CPU output (see module docstring).
# Words carry Whisper's leading space; _whisper_word_timings strips it.
BASE_WORDS = [
    (" Look", 0.000, 0.140),
    (" line", 0.140, 0.400),
    (" here,", 0.400, 0.780),
    (" body", 1.060, 1.420),
    (" value", 1.420, 1.720),
    (" here,", 1.720, 2.180),
    (" body", 2.520, 2.900),
    (" value", 2.900, 3.280),
    (" here,", 3.280, 3.640),
    (" body", 4.080, 4.360),
]
# Same words, small independent deltas (stand-in small-model output).
SMALL_WORDS = [
    (" Look", 0.010, 0.150),
    (" line", 0.150, 0.410),
    (" here,", 0.410, 0.790),
    (" body", 1.050, 1.410),
    (" value", 1.430, 1.730),
    (" here,", 1.710, 2.170),
    (" body", 2.530, 2.910),
    (" value", 2.890, 3.270),
    (" here,", 3.290, 3.650),
    (" body", 4.070, 4.350),
]

PARITY_TOLERANCE_S = 0.15


class FakeWhisperModel:
    """Stand-in for faster_whisper.WhisperModel: records constructions,
    returns a fixed per-model timing table. Two SEPARATE instances
    (base vs small) — the parity test compares two model outputs,
    never one output against itself."""

    constructions: list = []

    def __init__(self, model_size_or_path, device="auto", compute_type="default",
                 download_root=None, local_files_only=False, **kwargs):
        self.load_arg = model_size_or_path
        self.device = device
        self.compute_type = compute_type
        self.download_root = download_root
        self.local_files_only = local_files_only
        # Direct-layout load args are paths (<dir>/small); the model
        # name is the last path component either way.
        self.name = Path(str(model_size_or_path)).name
        FakeWhisperModel.constructions.append(self)

    def transcribe(self, audio_path, word_timestamps=False):
        table = SMALL_WORDS if self.name == "small" else BASE_WORDS
        words = [
            SimpleNamespace(word=w, start=s, end=e) for w, s, e in table
        ]
        segment = SimpleNamespace(words=words)
        return [segment], SimpleNamespace(language="en")


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch, tmp_path):
    """Fresh model cache, no env overrides, fake model class installed."""
    caption_generator._FW_MODEL = None
    caption_generator._FW_MODEL_KEY = None
    FakeWhisperModel.constructions.clear()
    for var in ("FAST_WHISPER_MODEL", "WHISPER_MODEL_DIR", "LOCAL_GPU_ENABLED"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("faster_whisper.WhisperModel", FakeWhisperModel)
    gpu_capability.clear_capability_cache()
    yield
    caption_generator._FW_MODEL = None
    caption_generator._FW_MODEL_KEY = None
    gpu_capability.clear_capability_cache()


@pytest.fixture()
def model_dir(tmp_path):
    """A WHISPER_MODEL_DIR with base + small in the direct layout."""
    root = tmp_path / "models"
    for name in ("base", "small"):
        (root / name).mkdir(parents=True)
        (root / name / "model.bin").write_bytes(b"fake-weights")
    return root


@pytest.fixture()
def fixture_audio(tmp_path):
    """A 1 s tone wav. Content is a stand-in: the mocked model never
    reads it. (The real repo audio is a git-ignored TTS cache file,
    so it cannot be a committed fixture.)"""
    path = tmp_path / "fixture.wav"
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(b"\x00\x00" * 16000)
    return str(path)


def _set_device(monkeypatch, device):
    """Point caption_generator at a fake whisper_device() answer."""
    reason = "CUDA available: test GPU" if device == "cuda" else "no GPU"
    monkeypatch.setattr(
        caption_generator,
        "whisper_device",
        lambda: {"device": device, "reason": reason},
    )


def test_cuda_available_uses_small_float16(monkeypatch, model_dir, fixture_audio):
    """CUDA -> small model, cuda device, float16, no network."""
    monkeypatch.setenv("WHISPER_MODEL_DIR", str(model_dir))
    _set_device(monkeypatch, "cuda")
    timings = caption_generator._whisper_word_timings(fixture_audio)
    assert len(FakeWhisperModel.constructions) == 1
    built = FakeWhisperModel.constructions[0]
    assert built.name == "small"
    assert built.device == "cuda"
    assert built.compute_type == "float16"
    assert built.local_files_only is True
    assert [t["word"] for t in timings] == [
        w.strip() for w, _, _ in SMALL_WORDS
    ]


def test_no_gpu_uses_base_int8(monkeypatch, model_dir, fixture_audio):
    """No GPU -> base model, cpu device, int8 (pre-Gate-3 behaviour)."""
    monkeypatch.setenv("WHISPER_MODEL_DIR", str(model_dir))
    _set_device(monkeypatch, "cpu")
    timings = caption_generator._whisper_word_timings(fixture_audio)
    assert len(FakeWhisperModel.constructions) == 1
    built = FakeWhisperModel.constructions[0]
    assert built.name == "base"
    assert built.device == "cpu"
    assert built.compute_type == "int8"
    assert built.local_files_only is True
    assert [t["word"] for t in timings] == [
        w.strip() for w, _, _ in BASE_WORDS
    ]


def test_local_gpu_enabled_off_forces_cpu_even_with_gpu(monkeypatch):
    """LOCAL_GPU_ENABLED=off -> cpu/base even when CUDA is present.

    This runs the REAL whisper_device() against a mocked CUDA
    capability snapshot — the full chain, not just the mock."""
    monkeypatch.setenv("LOCAL_GPU_ENABLED", "off")
    monkeypatch.setattr(
        gpu_capability,
        "get_gpu_capability",
        lambda **kwargs: {
            "available": True,
            "reason": "",
            "torch_cuda_available": True,
            "gpu_model": "NVIDIA GeForce RTX 5070 Laptop GPU",
        },
    )
    config = caption_generator._resolve_whisper_config()
    assert config["device"] == "cpu"
    assert config["model"] == "base"
    assert config["compute_type"] == "int8"


def test_env_override_wins_on_both_paths(monkeypatch, model_dir, fixture_audio):
    """FAST_WHISPER_MODEL overrides the model name on cuda AND cpu."""
    (model_dir / "tiny").mkdir(exist_ok=True)
    (model_dir / "tiny" / "model.bin").write_bytes(b"fake-weights")
    monkeypatch.setenv("WHISPER_MODEL_DIR", str(model_dir))
    monkeypatch.setenv("FAST_WHISPER_MODEL", "tiny")
    _set_device(monkeypatch, "cuda")
    caption_generator._whisper_word_timings(fixture_audio)
    built = FakeWhisperModel.constructions[0]
    assert built.name == "tiny"
    assert built.device == "cuda"
    assert built.compute_type == "float16"

    caption_generator._FW_MODEL = None
    caption_generator._FW_MODEL_KEY = None
    _set_device(monkeypatch, "cpu")
    caption_generator._whisper_word_timings(fixture_audio)
    built = FakeWhisperModel.constructions[1]
    assert built.name == "tiny"
    assert built.device == "cpu"
    assert built.compute_type == "int8"


def test_word_timing_parity_cpu_base_vs_mocked_gpu_small(
    monkeypatch, model_dir, fixture_audio
):
    """Same fixture, CPU base vs mocked-GPU small: same words, same
    order, per-word starts within 0.15 s — timings from the model,
    never estimated."""
    monkeypatch.setenv("WHISPER_MODEL_DIR", str(model_dir))
    _set_device(monkeypatch, "cpu")
    cpu_timings = caption_generator._whisper_word_timings(fixture_audio)
    caption_generator._FW_MODEL = None
    caption_generator._FW_MODEL_KEY = None
    _set_device(monkeypatch, "cuda")
    gpu_timings = caption_generator._whisper_word_timings(fixture_audio)

    # Two different model instances were consulted, not one output twice.
    assert len(FakeWhisperModel.constructions) == 2
    assert FakeWhisperModel.constructions[0].name == "base"
    assert FakeWhisperModel.constructions[1].name == "small"

    assert len(cpu_timings) == len(gpu_timings) == len(BASE_WORDS)
    assert [t["word"] for t in cpu_timings] == [
        t["word"] for t in gpu_timings
    ]
    # Verbatim passthrough: each side returns its own model's table.
    assert cpu_timings[3]["start"] == 1.06  # model said 1.06, not the
    assert gpu_timings[3]["start"] == 1.05  # 0.38 s/word estimate
    for cpu_t, gpu_t in zip(cpu_timings, gpu_timings):
        assert abs(cpu_t["start"] - gpu_t["start"]) <= PARITY_TOLERANCE_S


def test_absent_model_refuses_naming_download_command(
    monkeypatch, tmp_path, fixture_audio
):
    """No weights anywhere -> RuntimeError naming the approved
    download command; the real model is never constructed (no silent
    download, no bare stack trace as the user-facing error)."""
    empty_dir = tmp_path / "empty-models"
    empty_dir.mkdir()
    monkeypatch.setenv("WHISPER_MODEL_DIR", str(empty_dir))
    _set_device(monkeypatch, "cpu")
    with pytest.raises(RuntimeError) as excinfo:
        caption_generator._whisper_word_timings(fixture_audio)
    message = str(excinfo.value)
    assert "huggingface-cli download Systran/faster-whisper-base" in message
    assert "142 MB" in message
    assert "No download was attempted" in message
    assert str(empty_dir) in message

    _set_device(monkeypatch, "cuda")
    with pytest.raises(RuntimeError) as excinfo:
        caption_generator._whisper_word_timings(fixture_audio)
    message = str(excinfo.value)
    assert "huggingface-cli download Systran/faster-whisper-small" in message
    assert "486 MB" in message
    assert FakeWhisperModel.constructions == []


def test_hub_layout_is_found(monkeypatch, tmp_path, fixture_audio):
    """HF hub-cache layout resolves with download_root = the hub dir."""
    root = tmp_path / "models"
    snap = (
        root
        / "hub"
        / "models--Systran--faster-whisper-base"
        / "snapshots"
        / "20260101"
    )
    snap.mkdir(parents=True)
    (snap / "model.bin").write_bytes(b"fake-weights")
    monkeypatch.setenv("WHISPER_MODEL_DIR", str(root))
    _set_device(monkeypatch, "cpu")
    caption_generator._whisper_word_timings(fixture_audio)
    built = FakeWhisperModel.constructions[0]
    assert built.load_arg == "base"
    assert built.download_root == str(root / "hub")


def test_model_cache_keyed_by_device(monkeypatch, model_dir, fixture_audio):
    """Same model name on cpu then cuda loads twice (never returns a
    CPU-loaded model to a GPU caller — the old name-only cache key
    would have). The cache holds ONE model, so switching device
    reloads; repeating the same device/model hits the cache."""
    monkeypatch.setenv("WHISPER_MODEL_DIR", str(model_dir))
    monkeypatch.setenv("FAST_WHISPER_MODEL", "base")
    _set_device(monkeypatch, "cpu")
    caption_generator._whisper_word_timings(fixture_audio)
    _set_device(monkeypatch, "cuda")
    caption_generator._whisper_word_timings(fixture_audio)
    assert len(FakeWhisperModel.constructions) == 2
    assert FakeWhisperModel.constructions[0].device == "cpu"
    assert FakeWhisperModel.constructions[1].device == "cuda"
    # Same device/model again: cache hit, no third load.
    caption_generator._whisper_word_timings(fixture_audio)
    assert len(FakeWhisperModel.constructions) == 2
