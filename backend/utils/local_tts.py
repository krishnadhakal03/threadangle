"""Kokoro local-TTS tier (Phase 3, Gate 7) — CONDITIONAL, DORMANT.

A local voice that can replace Edge TTS — but only if it wins a
blind comparison the user runs by listening on his phone. Kokoro is
a voice change the user hears in every video, so the user decides
it by listening, not by a spec sheet.

DORMANT BY DESIGN — read this before flipping anything on.
The blind comparison (same 300-char BodyTruth script, synthesized
three ways: Edge TTS ``en-US-GuyNeural`` vs Kokoro ``af_heart`` vs
Kokoro ``am_adam``; order randomized, labels hidden, the user
scores each on naturalness 1–5, clarity 1–5, energy/fit 1–5) can
ONLY run on the laptop: the user listens on his phone, and there
is no GPU / kokoro install on this VM. So this module exists, is
structure-verified with a mocked pipeline, and is NOT adopted:
the live voice chain still uses Edge TTS unless ALL THREE keys
below turn:

* ``KOKORO_ENABLED=1`` (env; default ``0``), AND
* the model registry record for ``kokoro-82m`` has
  ``adopted: true`` (``backend/models.local.yaml``; ``false``
  until the comparison is won on the laptop), AND
* the model file is installed (registry says ``installed``).

Any one of those missing keeps Edge TTS. The comparison result
is recorded as the ``GATE7_COMPARISON`` fixture below (decision
``PENDING``); the laptop run fills it in. If Kokoro loses, the
gate ends in "not adopted", Edge stays the default, and the
report records the scores. No silent adoption, no silent drop.

Recorded deviation from the plan's letter (same shape as Gate 6).
The plan (§4 Gate 7 / §5 M5) says the model downloads "only on a
win". That letter cannot be followed here: the download is the
comparison's INPUT — the blind listen cannot run without the
model — so the download happens to RUN the comparison; what is
win-gated is ADOPTION (env flag + registry), not the download.

Package decision (in-gate, recorded): ``kokoro`` (torch-based),
NOT ``kokoro-onnx``. Reason: torch 2.9.1+cu128 is already present
for the SDXL/Wan tiers and ``kokoro==0.9.4`` is already pinned in
``backend/requirements-gpu.txt`` (Gate 1) — the ONNX build would
add a second TTS runtime to install, pin, and keep in sync for a
model that runs in ~0.5 GB either way, and it would split the
voice behaviour (ONNX vs torch pipelines can differ) from the
comparison the user actually listens to. Reconsider only if the
laptop micro-benchmark shows the torch pipeline missing the
< 2x real-time bar while ONNX would meet it.

API (kokoro 0.9.4, PyPI README — verified Dec 2, 2026):
``KPipeline(lang_code='a')`` for American English, then
``pipeline(text, voice='af_heart', speed=1, split_pattern=r'\\n+')``
yields ``(graphemes, phonemes, audio)`` per chunk, audio at
24,000 Hz. A voice may also be passed as a loaded tensor
(``torch.load('path/to/voice.pt')``) — this module always passes
the voice NAME, so only the three chosen voice files are ever
fetched (``af_heart`` + ``am_adam`` + ``af_bella``), never all 54.

Local-file wiring (honest note — verify on the laptop).
``KPipeline`` resolves weights and voices through huggingface_hub,
not from a path passed to the constructor: the loader below
passes ``model_filename`` (the recorded file name) when the
installed kokoro accepts it and falls back to the plain
constructor otherwise, and the log line records which path was
taken. The registry file at ``C:\\AI\\models\\kokoro\\
kokoro-v1_0.pth`` is the approved download target AND the gate
(``require_model`` refuses without it) — but the first laptop run
must confirm whether the pipeline picks the weights up from the
HF cache or needs ``HF_HUB_CACHE`` pointed at ``C:\\AI\\models``,
and record the outcome in the Gate 7 laptop notes before any
adoption decision. The same applies to the three voice files.
Windows prerequisite: espeak-ng (Kokoro uses it for the English
out-of-distribution fallback) — install it on the laptop before
the first synthesis.

Lazy load, always: neither ``kokoro`` nor ``torch`` is imported
at module top level — the backend boots with no GPU, no torch,
and no model installed (the R7 guard asserts the top level stays
clean). A missing model is a loud refusal naming the approved
download command (plan §5 M5: ``kokoro-v1_0.pth``, 327 MB);
nothing is ever downloaded here.

Kokoro gives no word timestamps — karaoke captions still come
from faster-whisper run on the Kokoro audio (Gate 3), unchanged.
"""
from __future__ import annotations

import copy
import logging
import os
import wave
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: Registry id (plan §5 M5).
MODEL_ID = "kokoro-82m"
#: Kokoro outputs 24 kHz audio (PyPI README).
SAMPLE_RATE = 24000
#: KPipeline language code for American English.
LANG_CODE = "a"
#: Default Kokoro voice (env ``KOKORO_VOICE`` overrides).
DEFAULT_VOICE = "af_heart"
#: Best alternate voice, chosen in-gate from the 54 voices:
#: American male, the closest register to an energetic
#: sports-broadcast delivery. Chosen from the published voice
#: list by accent + register, NOT by listening — the blind
#: listen is the decider, and the laptop run may substitute a
#: different alternate (recorded in the fixture if it does).
ALTERNATE_VOICE = "am_adam"
#: Second alternate (downloaded so the comparison has a spare
#: American female voice if ``af_heart`` misfires on the script).
SECOND_ALTERNATE_VOICE = "af_bella"
#: The ONLY voices this tier ever requests. Voice files are
#: ~0.1 MB each — these three are downloaded, not all 54.
KOKORO_VOICES: tuple[str, ...] = (
    DEFAULT_VOICE,
    ALTERNATE_VOICE,
    SECOND_ALTERNATE_VOICE,
)

#: Env values that count as "on" for KOKORO_ENABLED.
_ON_VALUES = {"1", "true", "yes", "on"}

#: The approved download command (plan §5 M5) — also recorded in
#: the registry; repeated here so the refusal message names it
#: even when the registry cannot be read.
DOWNLOAD_COMMAND = (
    "huggingface-cli download hexgrad/Kokoro-82M kokoro-v1_0.pth "
    "--local-dir C:\\AI\\models\\kokoro"
)
#: Voice-file downloads (one per chosen voice, ~0.1 MB each).
VOICE_DOWNLOAD_COMMANDS: dict[str, str] = {
    voice: (
        "huggingface-cli download hexgrad/Kokoro-82M "
        f"voices/{voice}.pt --local-dir C:\\AI\\models\\kokoro\\voices"
    )
    for voice in KOKORO_VOICES
}

#: The exact 300-char BodyTruth script for the blind comparison
#: AND the Gate 9 micro-benchmark (same text, both runs).
#: 300 chars, 56 words — verified by ``len()``; do not reword it
#: (rewording breaks comparability between the comparison and the
#: benchmark, and between the three takes).
COMPARISON_SCRIPT = (
    "Can you pass this test? Stand up from a chair ten times in "
    "thirty seconds — no hands, never stopping. People in the top "
    "fifth lived forty-five percent longer in a study of thirteen "
    "thousand adults. Try it now, count each rep, and comment your "
    "number below. Start with one a day. No gym, no equipment."
)

# ---------------------------------------------------------------------------
# The comparison (agreed BEFORE anyone listens) + its result fixture
# ---------------------------------------------------------------------------
#
# Verbatim from the plan (§4 Gate 7): "Same 300-char BodyTruth
# script, synthesized three ways: Edge TTS (en-US-GuyNeural, the
# current default) vs Kokoro af_heart vs Kokoro best alternate
# voice (chosen in-gate from the 54 voices, American-accent,
# energetic sports-broadcast delivery — the standing voice rule).
# Blind phone listen: order randomized, labels hidden, the user
# scores each on naturalness 1–5, clarity 1–5, energy/fit 1–5.
# Kokoro is adopted ONLY if it ties or beats Edge on total AND
# the user picks it blind. If it loses, the gate ends in
# 'not adopted', Edge stays the default, and the report records
# the scores."

GATE7_COMPARISON: dict[str, Any] = {
    "decision": "PENDING",
    "protocol": (
        "Same 300-char BodyTruth script, synthesized three ways: "
        "Edge TTS (en-US-GuyNeural, the current default) vs Kokoro "
        "af_heart vs Kokoro best alternate voice (chosen in-gate "
        "from the 54 voices, American-accent, energetic "
        "sports-broadcast delivery — the standing voice rule). "
        "Blind phone listen: order randomized, labels hidden, the "
        "user scores each on naturalness 1-5, clarity 1-5, "
        "energy/fit 1-5. Kokoro is adopted ONLY if it ties or beats "
        "Edge on total AND the user picks it blind. If it loses, "
        "the gate ends in 'not adopted', Edge stays the default, "
        "and the report records the scores."
    ),
    "script": COMPARISON_SCRIPT,
    "script_chars": len(COMPARISON_SCRIPT),
    "script_words": len(COMPARISON_SCRIPT.split()),
    "takes": [
        {
            "id": "take-edge",
            "provider": "edge_tts",
            "voice": "en-US-GuyNeural",
            "audio_file": None,
            "scores": None,  # {"naturalness": int, "clarity": int, "energy_fit": int}
            "total": None,
        },
        {
            "id": "take-kokoro-heart",
            "provider": "kokoro",
            "voice": "af_heart",
            "audio_file": None,
            "scores": None,
            "total": None,
        },
        {
            "id": "take-kokoro-adam",
            "provider": "kokoro",
            "voice": "am_adam",
            "audio_file": None,
            "scores": None,
            "total": None,
        },
    ],
    "blind_order": None,  # e.g. ["take-kokoro-adam", "take-edge", ...] — randomized on the laptop
    "user_pick": None,  # take id the user picked blind, or None
    "synth": None,  # {"synth_time_s": float, "audio_duration_s": float, "realtime_factor": float, "peak_ram_mb": float}
    "phone": None,
    "date": None,
    "decided_by": None,
}


def comparison_result() -> dict[str, Any]:
    """A copy of the Gate 7 comparison fixture (decision
    ``PENDING`` until the laptop run fills it in — the module
    constant is never mutated by a read)."""
    return copy.deepcopy(GATE7_COMPARISON)


# ---------------------------------------------------------------------------
# Adoption flag — env AND registry AND installed, all three must say yes
# ---------------------------------------------------------------------------


def kokoro_enabled() -> bool:
    """``KOKORO_ENABLED`` env flag. Default ``0`` (off)."""
    return str(os.getenv("KOKORO_ENABLED", "0")).strip().lower() in _ON_VALUES


def kokoro_voice() -> str:
    """``KOKORO_VOICE`` env voice (default ``af_heart``).

    The name is validated at synthesis time
    (:func:`resolve_voice`) — an unchosen voice is refused there,
    never silently swapped.
    """
    return str(os.getenv("KOKORO_VOICE", DEFAULT_VOICE)).strip() or DEFAULT_VOICE


def is_adopted(registry=None) -> bool:
    """Whether the registry record says this tier is adopted.

    ``False`` until the Gate 7 blind comparison is won on the
    laptop and the record is flipped to ``adopted: true`` in
    ``backend/models.local.yaml``. A registry failure is "not
    adopted", never a crash.
    """
    try:
        from utils.model_registry import get_registry

        record = (registry or get_registry()).get_model(MODEL_ID)
        return bool(record is not None and record.adopted)
    except Exception:  # noqa: BLE001 — registry failure = not adopted
        return False


def is_installed(registry=None) -> bool:
    """Whether the registry says the model file is installed.

    ``installed`` is COMPUTED from the file check, so it can
    never claim the model is present when it is not.
    """
    try:
        from utils.model_registry import get_registry

        record = (registry or get_registry()).get_model(MODEL_ID)
        return bool(record is not None and record.installed)
    except Exception:  # noqa: BLE001 — registry failure = not installed
        return False


def kokoro_available(registry=None) -> bool:
    """The live-path decision: env flag AND registry adoption AND
    installed model. All three must be true — the flag alone
    cannot switch the live path (the comparison has not been won
    yet), adoption alone cannot either, and an adopted tier with
    the file missing is refused, never attempted.
    """
    return bool(
        kokoro_enabled() and is_adopted(registry) and is_installed(registry)
    )


def require_model(registry=None):
    """Return the Kokoro registry record, or refuse loudly.

    The refusal names the approved download command (plan §5 M5)
    — never a silent download, never a silent fallback.
    """
    from utils.model_registry import get_registry

    return (registry or get_registry()).require_model(MODEL_ID)


def resolve_voice(voice: str | None) -> str:
    """Validate a Kokoro voice name against the three chosen
    voices. An unchosen voice is a loud refusal naming the
    three — never a silent swap to ``af_heart``."""
    name = (voice or DEFAULT_VOICE).strip() or DEFAULT_VOICE
    if name not in KOKORO_VOICES:
        raise ValueError(
            f"unknown Kokoro voice {name!r} — only the three chosen "
            f"voices are downloaded: {', '.join(KOKORO_VOICES)} "
            f"({VOICE_DOWNLOAD_COMMANDS.get(name, '') or 'see docs/PHASE3_GPU.md Gate 7'})"
        )
    return name


# ---------------------------------------------------------------------------
# Model loading (lazy kokoro/torch — laptop-only code path)
# ---------------------------------------------------------------------------


def _load_pipeline(model_path: str):
    """Build the Kokoro American-English pipeline from the weights.

    Lazy imports only — this function is never called on a machine
    without kokoro installed (``require_model`` refuses first when
    the file is absent, and the voice chain refuses first when the
    tier is not adopted). Returns a ``KPipeline`` callable:
    ``pipeline(text, voice=..., speed=..., split_pattern=...)``
    yielding ``(graphemes, phonemes, audio)`` per chunk at
    24,000 Hz.

    The ``model_filename`` kwarg is passed when the installed
    kokoro accepts it (kokoro 0.9.4); a ``TypeError`` falls back
    to the plain constructor — the log line records which path
    was taken, and the laptop run confirms how the weights
    resolve (see the module docstring's local-file note).
    """
    from kokoro import KPipeline

    filename = Path(model_path).name
    try:
        pipeline = KPipeline(lang_code=LANG_CODE, model_filename=filename)
        logger.info(
            "[LOCAL_TTS] Kokoro pipeline loaded (model_filename=%s)",
            filename,
        )
    except TypeError:
        pipeline = KPipeline(lang_code=LANG_CODE)
        logger.info(
            "[LOCAL_TTS] Kokoro pipeline loaded (plain constructor — "
            "installed kokoro takes no model_filename)"
        )
    return pipeline


# ---------------------------------------------------------------------------
# WAV writing + duration (stdlib only — no soundfile dependency)
# ---------------------------------------------------------------------------


def _write_wav(audio_chunks, out_path: Path) -> int:
    """Concatenate float32 audio chunks (24 kHz, mono) into one
    16-bit PCM WAV. Returns the total sample count."""
    import numpy as np

    arrays = []
    total = 0
    for chunk in audio_chunks:
        arr = np.asarray(chunk, dtype=np.float32).reshape(-1)
        if arr.size == 0:
            continue
        arrays.append(arr)
        total += int(arr.size)
    if total == 0:
        raise RuntimeError("Kokoro produced no audio for the text")
    audio = np.concatenate(arrays) if len(arrays) > 1 else arrays[0]
    pcm = np.clip(audio, -1.0, 1.0)
    pcm = (pcm * 32767.0).astype(np.int16)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out_path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(pcm.tobytes())
    return total


def measure_wav_duration_seconds(path: str | Path) -> float:
    """Duration of a WAV file from its header (stdlib wave — no
    estimation, no ffprobe needed)."""
    with wave.open(str(path), "rb") as wav:
        frames = wav.getnframes()
        rate = wav.getframerate()
    if rate <= 0 or frames <= 0:
        raise RuntimeError(f"no audio frames in {path}")
    return frames / rate


# ---------------------------------------------------------------------------
# Public seam: (text, voice) -> wav path + provider + measured duration
# ---------------------------------------------------------------------------


def synthesize_kokoro(
    text: str,
    out_path: str | Path,
    *,
    voice: str | None = None,
    speed: float = 1.0,
    pipeline=None,
    registry=None,
) -> dict[str, Any]:
    """Synthesize ``text`` with Kokoro to a WAV file.

    Returns ``{"audio_file", "provider": "kokoro", "voice",
    "duration_s", "sample_rate", "synth_time_s"}``. ``duration_s``
    is MEASURED from the written WAV header, never estimated from
    the text. ``pipeline`` is injectable for tests (a callable
    ``pipeline(text, voice=..., speed=..., split_pattern=...)``
    yielding ``(graphemes, phonemes, audio)``) — with one injected,
    no model file, GPU, or kokoro install is needed. Without one,
    the model file is required (``require_model`` refuses naming
    the approved download command) and the pipeline is loaded
    lazily. Kokoro gives no word timestamps — karaoke captions
    still come from faster-whisper run on this audio (Gate 3).
    """
    import time

    if not (text or "").strip():
        raise ValueError("Kokoro synthesis needs non-empty text")
    voice_name = resolve_voice(voice)
    out_path = Path(out_path)
    if pipeline is None:
        record = require_model(registry)
        pipeline = _load_pipeline(str(record.local_path))

    started = time.time()
    chunks: list = []
    for _gs, _ps, audio in pipeline(
        text, voice=voice_name, speed=speed, split_pattern=r"\n+"
    ):
        chunks.append(audio)
    synth_time = time.time() - started
    total_samples = _write_wav(chunks, out_path)
    duration = total_samples / SAMPLE_RATE
    logger.info(
        "[LOCAL_TTS] kokoro voice=%s duration=%.2fs synth=%.2fs "
        "(%.2fx real-time): %s",
        voice_name, duration, synth_time,
        (synth_time / duration if duration > 0 else 0.0), out_path,
    )
    return {
        "audio_file": str(out_path),
        "provider": "kokoro",
        "voice": voice_name,
        "duration_s": round(duration, 3),
        "sample_rate": SAMPLE_RATE,
        "synth_time_s": round(synth_time, 3),
    }
